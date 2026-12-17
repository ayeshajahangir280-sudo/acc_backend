"""Invoice number allocation: ranges handed to salespeople, strict sequential claiming, cancellation.

Rules enforced here (and by the database constraints on the models):
- ranges of one organization never overlap, so two people can never hold the same number;
- a number is claimed only when a submission or a cancellation is actually created, and always the lowest unused one;
- a claimed number is recorded forever (InvoiceNumberUse, unique per organization) and never returns to the pool.
"""
from django.db import transaction
from django.db.models import F

from apps.core import audit
from apps.core.errors import DomainError
from apps.organizations.models import Membership, Organization

from .models import InvoiceNumberRange, InvoiceNumberUse, InvoiceSubmission

MAX_SPAN = 100_000
MAX_NUMBER = 999_999_999_999
Kind = InvoiceNumberUse.Kind


def _lock_org(org):
    Organization.objects.select_for_update().only("id").get(pk=org.pk)  # serialises allocation changes per organization


def _check_bounds(start, end):
    for label, v in (("starting", start), ("ending", end)):
        if not isinstance(v, int) or v < 1 or v > MAX_NUMBER:
            raise DomainError(f"The {label} number must be a whole number of at least 1.", "invalid_range")
    if end < start:
        raise DomainError("The ending number cannot be lower than the starting number.", "invalid_range")
    if end - start + 1 > MAX_SPAN:
        raise DomainError(f"A range can hold at most {MAX_SPAN:,} numbers.", "invalid_range")


def _check_free(org, start, end, exclude_pk=None):
    clash = InvoiceNumberRange.objects.filter(organization=org, start_no__lte=end, end_no__gte=start).exclude(pk=exclude_pk).first()
    if clash is not None:
        raise DomainError(f"{clash.start_no}–{clash.end_no} is already allocated to {clash.salesperson.get_username()}. "
                          "Ranges cannot overlap.", "range_overlap")
    # Numbers typed in by hand before allocation existed must not collide with the new range.
    assigned = set(InvoiceNumberUse.objects.filter(organization=org).values_list("number", flat=True))  # handed out by this system
    typed = [k for k in InvoiceSubmission.objects.filter(organization=org).values_list("number_key", flat=True) if k.isdigit()]
    taken = sorted(int(k) for k in typed if start <= int(k) <= end and int(k) not in assigned)
    already = InvoiceNumberUse.objects.filter(organization=org, number__gte=start, number__lte=end).exclude(number_range_id=exclude_pk)
    if already.exists():
        taken.append(already.first().number)
    if taken:
        raise DomainError(f"Invoice number {taken[0]} was already used, so this range cannot include it.", "range_has_used_numbers")


def _salesperson(org, user_id):
    m = Membership.objects.filter(organization=org, user_id=user_id, is_active=True, role=Membership.Role.SALES).select_related("user").first()
    if m is None:
        raise DomainError("Choose an active member with the Sales role.", "invalid_salesperson")
    return m.user


@transaction.atomic
def create_range(org, actor, *, salesperson_id, start, end):
    _lock_org(org)
    _check_bounds(start, end)
    user = _salesperson(org, salesperson_id)
    _check_free(org, start, end)
    rng = InvoiceNumberRange.objects.create(organization=org, salesperson=user, start_no=start, end_no=end, next_no=start, created_by=actor)
    audit.record(org, actor, rng, {"salesperson": [None, user.get_username()], "start": [None, start], "end": [None, end]})
    return rng


@transaction.atomic
def update_range(org, actor, rng, *, start=None, end=None):
    """Extend (or shorten the unused tail of) a range. The start can only move while nothing has been used."""
    _lock_org(org)
    rng = InvoiceNumberRange.objects.select_for_update().get(pk=rng.pk, organization=org)
    new_start = rng.start_no if start is None else start
    new_end = rng.end_no if end is None else end
    _check_bounds(new_start, new_end)
    used = rng.next_no - rng.start_no
    if new_start != rng.start_no and used:
        raise DomainError("The starting number cannot change once numbers have been used.", "range_in_use")
    if new_end < rng.next_no - 1:
        raise DomainError(f"Numbers up to {rng.next_no - 1} are already used, so the range cannot end before that.", "range_in_use")
    _check_free(org, new_start, new_end, exclude_pk=rng.pk)
    before = {"start": rng.start_no, "end": rng.end_no}
    rng.start_no, rng.end_no = new_start, new_end
    if not used:
        rng.next_no = new_start
    rng.save()
    audit.record(org, actor, rng, audit.diff(before, {"start": rng.start_no, "end": rng.end_no}))
    return rng


def has_ranges(org, user):
    return InvoiceNumberRange.objects.filter(organization=org, salesperson=user).exists()


def peek_next(org, user):
    """The number this person would get now (read-only: nothing is reserved)."""
    rng = InvoiceNumberRange.objects.filter(organization=org, salesperson=user).filter(next_no__lte=F("end_no")).order_by("start_no").first()
    return (rng, rng.next_no) if rng else (None, None)


def claim(org, user, kind, *, submission=None, reason="", expected=None):
    """Take the next number for `user`. Must run inside the caller's transaction so a later failure gives it back.

    The range row is locked, so two requests for the same person queue up and receive consecutive numbers."""
    rng = (InvoiceNumberRange.objects.select_for_update().filter(organization=org, salesperson=user)
           .filter(next_no__lte=F("end_no")).order_by("start_no").first())
    if rng is None:
        raise DomainError("You have no invoice numbers left. Ask accounting to allocate a new range.", "range_exhausted")
    number = rng.next_no
    if expected is not None and expected != number:
        raise DomainError(f"Your next invoice number is now {number}. Reload the page.", "number_mismatch")
    rng.next_no = number + 1
    rng.save(update_fields=["next_no", "updated_at"])
    use = InvoiceNumberUse.objects.create(organization=org, number_range=rng, number=number, kind=kind, submission=submission,
                                          reason=reason, used_by=user)
    return rng, use


@transaction.atomic
def cancel_next(org, user, reason):
    """Mark the current number as cancelled. It stays on record for good and the next number moves on."""
    reason = " ".join(str(reason or "").split())
    if len(reason) < 3:
        raise DomainError("Say why this invoice number is being cancelled.", "reason_required")
    rng, use = claim(org, user, Kind.CANCELLED, reason=reason[:300])
    audit.record(org, user, use, {"status": [None, "cancelled"], "number": [None, use.number]}, reason=reason[:300])
    return use


def resubmittable(org, user):
    """Numbers of this person's submissions that accounting rejected (they may be submitted again, once)."""
    rows = InvoiceNumberUse.objects.filter(organization=org, used_by=user, kind=Kind.SUBMITTED, submission__status="rejected")
    return sorted(rows.values_list("number", flat=True))


def stats(rng):
    used = rng.uses.filter(kind=Kind.SUBMITTED).count()
    cancelled = rng.uses.filter(kind=Kind.CANCELLED).count()
    total = rng.end_no - rng.start_no + 1
    return {"total": total, "used": used, "cancelled": cancelled, "remaining": rng.end_no - rng.next_no + 1,
            "last_used": rng.next_no - 1 if rng.next_no > rng.start_no else None,
            "next": rng.next_no if rng.next_no <= rng.end_no else None}
