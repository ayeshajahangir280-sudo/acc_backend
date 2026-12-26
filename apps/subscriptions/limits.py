"""Invoice and user limits, enforced where documents and memberships are created (not in the UI)."""
from django.utils import timezone

from apps.core.errors import Forbidden

from . import access


def invoices_this_month(org):
    """Invoices issued this (Dubai) month. A slot is used when an invoice is posted and is NOT given back by voiding it:
    a voided invoice that had been posted still counts. The one exception is a correction (void + repost), whose
    voided original is replaced by the new invoice, so the pair uses a single slot."""
    from django.db.models import Q

    from apps.core.models import AuditEntry
    from apps.sales.models import SalesInvoice

    start = timezone.localdate().replace(day=1)
    corrected = AuditEntry.objects.filter(organization=org, action="correct", record_type="sales.salesinvoice").values("record_id")
    return (SalesInvoice.objects.filter(organization=org, kind="invoice", created_at__date__gte=start)
            .filter(Q(status="posted") | Q(status="void", journal__isnull=False))
            .exclude(status="void", pk__in=corrected).count())


def used_seats(org, include_pending=True):
    from apps.organizations.models import Invitation, Membership

    n = Membership.objects.filter(organization=org, is_active=True).count()
    if include_pending:
        n += Invitation.objects.filter(organization=org, accepted_at__isnull=True, cancelled_at__isnull=True, expires_at__gt=timezone.now()).count()
    return n


def seat_cap(plan):
    """How many users a plan allows. "Multiple users" is a Premium feature in the price list, so a plan without it is single-user.
    With it, plan.max_users is the configurable cap (empty = unlimited; the administrator sets the number)."""
    if "multiple_users" not in (plan.features or []):
        return 1
    return plan.max_users


def check_invoice(org):
    sub = access.current(org)
    if sub is None or sub.plan.max_invoices_per_month is None:
        return
    if invoices_this_month(org) >= sub.plan.max_invoices_per_month:
        raise Forbidden(f"The {sub.plan.name} plan allows {sub.plan.max_invoices_per_month} invoices a month and this month's limit is used up. "
                        "Upgrade the plan to issue more.", "invoice_limit_reached")


def check_seat(org, include_pending=True):
    sub = access.current(org)
    cap = None if sub is None else seat_cap(sub.plan)
    if cap is None:
        return
    if used_seats(org, include_pending) >= cap:
        raise Forbidden(f"The {sub.plan.name} plan allows {cap} user(s) and all seats are used. Upgrade the plan to add more.",
                        "user_limit_reached")
