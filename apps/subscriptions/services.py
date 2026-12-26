"""Subscription changes. Only platform administrators call these; every change writes a SubscriptionEvent."""
import calendar
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from apps.core.errors import DomainError

from . import access, limits
from .models import Plan, Subscription, SubscriptionEvent


def add_period(start, period):
    """The last day covered by a period beginning on `start`."""
    if period == "annual":
        try:
            nxt = start.replace(year=start.year + 1)
        except ValueError:  # 29 Feb
            nxt = start.replace(year=start.year + 1, day=28)
    else:
        month = start.month % 12 + 1
        year = start.year + (start.month == 12)
        nxt = date(year, month, min(start.day, calendar.monthrange(year, month)[1]))
    return nxt - timedelta(days=1)


def _price(plan, period):
    return plan.annual_price if period == "annual" else plan.monthly_price


def _event(sub, action, actor, from_plan=None, to_plan=None, note="", **detail):
    return SubscriptionEvent.objects.create(organization_id=sub.organization_id, action=action, from_plan=from_plan, to_plan=to_plan,
                                            detail={k: str(v) for k, v in detail.items()}, note=note[:300], actor=actor)


def _plan(code_or_id, *, assignable=True):
    plan = Plan.objects.filter(pk=code_or_id).first() if str(code_or_id).isdigit() else Plan.objects.filter(code=code_or_id).first()
    if plan is None:
        raise DomainError("Plan not found.", "plan_not_found")
    if assignable and not plan.is_active:
        raise DomainError("This plan is not available for new assignments.", "plan_inactive")
    if assignable and plan.pricing_status != Plan.Pricing.CONFIRMED:
        raise DomainError(f"The {plan.name} plan still has proposed (illustrative) pricing. Confirm its prices before assigning it to an "
                          "organization.", "plan_not_confirmed")
    return plan


def _period(value):
    if value not in ("monthly", "annual"):
        raise DomainError("Billing period must be monthly or annual.", "invalid_period")
    return value


@transaction.atomic
def assign(org, actor, *, plan, billing_period="monthly", start=None, grace_days=7, notes=""):
    if Subscription.objects.filter(organization=org).exists():
        raise DomainError("This organization already has a subscription. Change its plan instead.", "already_subscribed")
    plan, billing_period = _plan(plan), _period(billing_period)
    start = start or timezone.localdate()
    sub = Subscription.objects.create(organization=org, plan=plan, billing_period=billing_period, started_on=start, current_period_start=start,
                                      current_period_end=add_period(start, billing_period), grace_days=grace_days, price=_price(plan, billing_period),
                                      currency=plan.currency, notes=notes[:300])
    _event(sub, "assigned", actor, to_plan=plan, period=billing_period, price=sub.price)
    return sub


@transaction.atomic
def change_plan(org, actor, *, plan, billing_period=None, note=""):
    sub = Subscription.objects.select_for_update().select_related("plan").get(organization=org)
    new, period = _plan(plan), _period(billing_period or sub.billing_period)
    if new.pk == sub.plan_id and period == sub.billing_period:
        raise DomainError("The organization is already on this plan and billing period.", "no_change")
    if new.max_users is not None and limits.used_seats(org, include_pending=False) > new.max_users:
        raise DomainError(f"{new.name} allows {new.max_users} user(s) but {limits.used_seats(org, include_pending=False)} are active. "
                          "Deactivate users first.", "downgrade_blocked")
    old = sub.plan
    action = ("upgraded" if new.sort_order > old.sort_order else "downgraded" if new.sort_order < old.sort_order else "period_changed")
    sub.plan, sub.billing_period, sub.price, sub.currency = new, period, _price(new, period), new.currency
    sub.save()  # the paid-for period is left alone: the new plan applies immediately and prices apply from the next renewal
    _event(sub, action, actor, from_plan=old, to_plan=new, note=note, period=period, price=sub.price)
    return sub


@transaction.atomic
def renew(org, actor, *, note=""):
    """Extend by one billing period. The payment itself happens outside the software; the note records its reference."""
    sub = Subscription.objects.select_for_update().select_related("plan").get(organization=org)
    today = timezone.localdate()
    start = sub.current_period_end + timedelta(days=1) if sub.current_period_end >= today else today
    sub.current_period_start, sub.current_period_end = start, add_period(start, sub.billing_period)
    sub.price, sub.currency, sub.status = _price(sub.plan, sub.billing_period), sub.plan.currency, "active"
    sub.save()
    _event(sub, "renewed", actor, to_plan=sub.plan, note=note, until=sub.current_period_end, price=sub.price)
    return sub


@transaction.atomic
def set_status(org, actor, status, note=""):
    if status not in ("active", "suspended", "cancelled"):
        raise DomainError("Status must be active, suspended or cancelled.", "invalid_status")
    sub = Subscription.objects.select_for_update().get(organization=org)
    old, sub.status = sub.status, status
    sub.save()
    _event(sub, "status_changed", actor, note=note, **{"from": old, "to": status})
    return sub


def sync_all(today=None):
    """For a scheduler: persist the computed grace / expired state and record it in the history. Returns the number changed."""
    n = 0
    for sub in Subscription.objects.select_related("plan"):
        eff = access.effective_status(sub, today)
        if eff in ("grace", "expired") and sub.status != eff:
            sub.status = eff
            sub.save(update_fields=["status", "updated_at"])
            _event(sub, "grace" if eff == "grace" else "expired", None, to_plan=sub.plan)
            n += 1
    return n
