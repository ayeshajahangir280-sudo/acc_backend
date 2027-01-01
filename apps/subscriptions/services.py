"""Subscription changes. Only platform administrators call these; every change writes a SubscriptionEvent."""
import calendar
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from apps.core.errors import DomainError

from . import access, limits
from .models import EINVOICE_QUOTA, EINVOICING_PLAN, Plan, Subscription, SubscriptionEvent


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


def _price(plan, period, einvoicing=False):
    price = plan.annual_price if period == "annual" else plan.monthly_price
    if einvoicing and plan.code != EINVOICING_PLAN:
        price += _price(Plan.objects.get(code=EINVOICING_PLAN), period)
    return price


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
def assign(org, actor, *, plan, billing_period="monthly", start=None, grace_days=7, notes="", trial_days=None, payment=None, einvoicing=False):
    """trial_days: an explicitly authorised trial (no payment, ends after that many days). payment: dict of a payment already received."""
    if Subscription.objects.filter(organization=org).exists():
        raise DomainError("This organization already has a subscription. Change its plan instead.", "already_subscribed")
    plan, billing_period = _plan(plan), _period(billing_period)
    start = start or timezone.localdate()
    end = start + timedelta(days=int(trial_days) - 1) if trial_days else add_period(start, billing_period)
    addon = bool(einvoicing) and plan.code != EINVOICING_PLAN
    quota = EINVOICE_QUOTA[billing_period] if addon or plan.code == EINVOICING_PLAN else None
    sub = Subscription.objects.create(organization=org, plan=plan, billing_period=billing_period, started_on=start, current_period_start=start,
                                      einvoicing_addon=addon, einvoice_quota=quota,
                                      current_period_end=end, grace_days=grace_days, price=_price(plan, billing_period, addon),
                                      currency=plan.currency, notes=notes[:300], is_trial=bool(trial_days))
    _event(sub, "trial_started" if trial_days else "assigned", actor, to_plan=plan, period=billing_period, price=sub.price, until=end)
    if payment is not None:
        _record_payment(sub, actor, payment)
        _event(sub, "payment_recorded", actor, to_plan=plan, amount=payment["amount"], until=end)
    return sub


def _check_duplicate(sub, payment):
    from .models import SubscriptionPayment

    ref = (payment.get("reference") or "").strip()
    dup = SubscriptionPayment.objects.filter(organization_id=sub.organization_id)
    dup = dup.filter(reference__iexact=ref) if ref else dup.filter(amount=payment["amount"], paid_on=payment["paid_on"], method=payment.get("method", ""), reference="")
    if dup.exists():
        raise DomainError("This payment has already been recorded" + (f" (reference {ref})." if ref else " (same amount, date and method). Add a reference if it is a different payment."),
                          "duplicate_payment")


def _record_payment(sub, actor, payment):
    """Store a manually recorded payment. Duplicate protection: the same reference, or (without a reference) the same amount, date and
    method, is refused for this organization. Call with the subscription row locked (inside the caller's transaction)."""
    from .models import SubscriptionPayment

    _check_duplicate(sub, payment)
    ref = (payment.get("reference") or "").strip()
    return SubscriptionPayment.objects.create(organization_id=sub.organization_id, subscription=sub, currency=sub.currency, period_start=sub.current_period_start,
                                              period_end=sub.current_period_end, recorded_by=actor, **{**payment, "reference": ref})


@transaction.atomic
def change_plan(org, actor, *, plan, billing_period=None, note="", einvoicing=None):
    sub = Subscription.objects.select_for_update().select_related("plan").get(organization=org)
    new, period = _plan(plan), _period(billing_period or sub.billing_period)
    addon = (sub.einvoicing_addon if einvoicing is None else bool(einvoicing)) and new.code != EINVOICING_PLAN
    if new.pk == sub.plan_id and period == sub.billing_period and addon == sub.einvoicing_addon:
        raise DomainError("The organization is already on this plan and billing period.", "no_change")
    cap = limits.seat_cap(new)
    if cap is not None and limits.used_seats(org, include_pending=False) > cap:
        raise DomainError(f"{new.name} allows {cap} user(s) but {limits.used_seats(org, include_pending=False)} are active. "
                          "Deactivate users first.", "downgrade_blocked")
    old = sub.plan
    action = ("upgraded" if new.sort_order > old.sort_order else "downgraded" if new.sort_order < old.sort_order else "period_changed")
    if new.code != EINVOICING_PLAN and not addon:
        sub.einvoice_quota = None
    elif sub.einvoice_quota is not None or not (sub.einvoicing_addon or old.code == EINVOICING_PLAN):
        sub.einvoice_quota = EINVOICE_QUOTA[period]
    sub.plan, sub.billing_period, sub.einvoicing_addon = new, period, addon
    sub.price, sub.currency = _price(new, period, addon), new.currency
    sub.save()  # the paid-for period is left alone: the new plan applies immediately and prices apply from the next renewal
    _event(sub, action, actor, from_plan=old, to_plan=new, note=note, period=period, price=sub.price)
    return sub


@transaction.atomic
def renew(org, actor, *, note="", payment=None):
    """Extend by one billing period. The payment itself happens outside the software; the note records its reference."""
    sub = Subscription.objects.select_for_update().select_related("plan").get(organization=org)
    if payment is not None:  # duplicate check first (under the subscription lock) so a refused payment changes nothing
        probe = dict(payment)
        _check_duplicate(sub, probe)
    today = timezone.localdate()
    start = sub.current_period_end + timedelta(days=1) if sub.current_period_end >= today else today
    sub.current_period_start, sub.current_period_end = start, add_period(start, sub.billing_period)
    sub.price, sub.currency, sub.status = _price(sub.plan, sub.billing_period, sub.einvoicing_addon), sub.plan.currency, "active"
    if payment is not None:
        sub.is_trial = False  # a payment ends the trial
    sub.save()
    _event(sub, "renewed", actor, to_plan=sub.plan, note=note, until=sub.current_period_end, price=sub.price)
    if payment is not None:
        _record_payment(sub, actor, payment)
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
