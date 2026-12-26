"""The only place submissions change. Nothing here imports a posting service: a submission never affects the books."""
import os
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core import audit, perms
from apps.core.errors import DomainError, Forbidden
from apps.organizations.access import scope_for_membership
from apps.organizations.models import Branch, Membership
from apps.parties.models import Party

from . import allocation

from .models import InvoiceNumberRange, InvoiceNumberUse, InvoiceSubmission, Notification, number_key

MAX_BYTES = 10 * 1024 * 1024
# The content decides the type; the file name and the browser's content type are not trusted.
SIGNATURES = ((b"%PDF-", "pdf", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "png", "image/png"), (b"\xff\xd8\xff", "jpg", "image/jpeg"))
S = InvoiceSubmission.Status
TRANSITIONS = {
    S.PENDING: {S.IN_REVIEW, S.PROCESSED, S.REJECTED},
    S.IN_REVIEW: {S.PENDING, S.PROCESSED, S.REJECTED},
    S.PROCESSED: set(),  # final; the invoice link and notes can still be filled in
    S.REJECTED: set(),  # final; the salesperson submits a corrected version
}


def inspect_upload(upload):
    """Returns (extension, content type) or raises."""
    if upload is None:
        raise DomainError("Attach a photo or PDF of the invoice.", "file_required")
    if upload.size > MAX_BYTES:
        raise DomainError("The file is larger than 10 MB.", "file_too_large")
    head = upload.read(8)
    upload.seek(0)
    for signature, ext, ctype in SIGNATURES:
        if head.startswith(signature):
            return ext, ctype
    raise DomainError("The file must be a JPG, PNG or PDF.", "file_invalid_type")


def _duplicate():
    return DomainError("This invoice number has already been submitted. If it needs correcting, ask accounting to reject "
                       "the earlier submission first.", "duplicate_invoice_number")


def review_scope(membership):
    """None = every submission of the organization; otherwise the branch ids this person may review.

    Branch limits only mean something once the organization has branches: without any, nobody could be assigned one."""
    scope = scope_for_membership(membership)
    if scope is not None and not Branch.objects.filter(organization_id=membership.organization_id).exists():
        return None
    return scope


def reviewers(org, branch_id, exclude_user_id=None):
    """Active members who may review a submission of this branch."""
    out = []
    for m in Membership.objects.filter(organization=org, is_active=True).select_related("user"):
        if m.user_id == exclude_user_id or not perms.has(m, "sales_submissions", perms.EDIT):
            continue
        scope = review_scope(m)
        if scope is None or branch_id in scope:
            out.append(m.user)
    return out


def notify(submission, users, message):
    Notification.objects.bulk_create([Notification(organization_id=submission.organization_id, user=u, submission=submission,
                                                   message=message[:300]) for u in users])


def parse_amount(raw):
    try:
        amount = Decimal(str(raw).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        raise DomainError("Enter the invoice amount as a number.", "invalid_amount")
    if not amount.is_finite() or amount <= 0:
        raise DomainError("The invoice amount must be greater than zero.", "invalid_amount")
    if amount != amount.quantize(Decimal("0.01")):
        raise DomainError("The invoice amount can have at most 2 decimal places.", "invalid_amount")
    if amount >= Decimal("1000000000000"):
        raise DomainError("The invoice amount is too large.", "invalid_amount")
    return amount.quantize(Decimal("0.01"))


def _customer(org, customer_id):
    party = Party.objects.filter(pk=customer_id, organization=org).first() if str(customer_id or "").isdigit() else None
    if party is None or not party.is_active or party.kind not in ("customer", "both"):
        raise DomainError("Choose a customer from the list.", "invalid_customer")
    return party


def _typed_number_reserved(org, key):
    if key.isdigit() and InvoiceNumberRange.objects.filter(organization=org, start_no__lte=int(key), end_no__gte=int(key)).exists():
        raise DomainError("That number belongs to an allocated range. Numbers in a range are assigned automatically.", "number_reserved")


def submit(org, user, *, invoice_number, upload, notes="", branch=None, customer_id=None, amount=None, resubmit=None):
    ext, ctype = inspect_upload(upload)
    customer = _customer(org, customer_id)
    amount = parse_amount(amount)
    managed = allocation.has_ranges(org, user)
    number = " ".join(str(invoice_number or "").split())
    expected = int(number) if number.isdigit() else None
    if managed:
        # The number is assigned, never chosen. A typed number is only accepted if it is exactly the one assigned.
        if number and expected is None:
            raise DomainError("Your invoice number is assigned automatically.", "number_mismatch")
    else:
        if not number:
            raise DomainError("Enter the invoice number.", "invoice_number_required")
        if len(number) > 64:
            raise DomainError("The invoice number is too long (64 characters at most).", "invoice_number_too_long")
        key = number_key(number)
        _typed_number_reserved(org, key)
        if InvoiceSubmission.objects.filter(organization=org, number_key=key).exclude(status=S.REJECTED).exists():
            raise _duplicate()
    original_name = os.path.basename(upload.name or f"invoice.{ext}")[-200:]
    sub = InvoiceSubmission(organization=org, branch=branch, notes=str(notes or "")[:1000], file_name=original_name, content_type=ctype,
                            size=upload.size, submitted_by=user, customer=customer, amount=amount)
    sub.file.save(f"upload.{ext}", upload, save=False)
    try:
        with transaction.atomic():
            if managed:
                use = _assign_number(org, user, sub, expected, resubmit)
                number = str(use.number)
            sub.invoice_number, sub.number_key = number, number_key(number)
            sub.save()
            if managed:
                InvoiceNumberUse.objects.filter(pk=use.pk).update(submission=sub)
            audit.record(org, user, sub, {"status": [None, S.PENDING], "customer": [None, customer.name], "amount": [None, str(amount)]})
            notify(sub, reviewers(org, sub.branch_id, user.id), f"New invoice {number} submitted by {user.get_username()}")
    except IntegrityError:  # two people submitting the same number at the same moment
        sub.file.delete(save=False)
        raise _duplicate()
    except Exception:
        sub.file.delete(save=False)
        raise
    return sub


def _assign_number(org, user, sub, expected, resubmit):
    """Claim the next number (or re-take one of the caller's own rejected numbers). Runs inside submit()'s transaction."""
    if resubmit not in (None, ""):
        raw = str(resubmit)
        use = (InvoiceNumberUse.objects.select_for_update().filter(organization=org, used_by=user, kind=InvoiceNumberUse.Kind.SUBMITTED,
                                                                   number=int(raw)).first() if raw.isdigit() else None)
        if use is None or use.submission is None or use.submission.status != S.REJECTED:
            raise DomainError("Only a number that accounting rejected can be submitted again.", "number_not_resubmittable")
        if expected is not None and expected != use.number:
            raise DomainError("The number does not match the one being submitted again.", "number_mismatch")
        return use
    _, use = allocation.claim(org, user, InvoiceNumberUse.Kind.SUBMITTED, expected=expected)
    return use


def _check_invoice(sub, invoice):
    if invoice.organization_id != sub.organization_id:
        raise DomainError("Sales invoice not found.", "invalid_invoice")
    if invoice.kind != "invoice" or invoice.status != "posted":
        raise DomainError("Link a posted sales invoice (not a return or a void one).", "invalid_invoice")
    if InvoiceSubmission.objects.filter(organization_id=sub.organization_id, sales_invoice=invoice).exclude(pk=sub.pk).exists():
        raise DomainError(f"{invoice.number} is already linked to another submission.", "invoice_already_linked")


@transaction.atomic
def review(submission, user, *, status=None, feedback=None, internal_notes=None, sales_invoice=None, set_invoice=False):
    """Accounting's changes. `set_invoice` distinguishes "clear the link" from "leave it alone"."""
    sub = InvoiceSubmission.objects.select_for_update().get(pk=submission.pk)
    before = {"status": sub.status, "feedback": sub.feedback, "internal_notes": sub.internal_notes,
              "sales_invoice": sub.sales_invoice.number if sub.sales_invoice_id else None}
    changed_status = bool(status) and status != sub.status
    if changed_status:
        if status not in TRANSITIONS.get(sub.status, set()):
            raise DomainError(f"A {sub.get_status_display().lower()} submission cannot be changed to that status.", "invalid_transition")
        if status == S.REJECTED and not str(feedback or "").strip():
            raise DomainError("Give the reason for rejecting it.", "reason_required")
    if feedback is not None:
        sub.feedback = str(feedback).strip()[:500]
        if sub.status == S.REJECTED and not sub.feedback:
            raise DomainError("Give the reason for rejecting it.", "reason_required")
    if internal_notes is not None:
        sub.internal_notes = str(internal_notes)[:2000]
    if changed_status:
        sub.status = status
    if set_invoice:
        if sales_invoice is not None:
            if sub.status == S.REJECTED:
                raise DomainError("A rejected submission cannot be linked to an invoice.", "invalid_invoice")
            _check_invoice(sub, sales_invoice)
        sub.sales_invoice = sales_invoice
    now = timezone.now()
    sub.reviewed_by, sub.reviewed_at = user, now
    if changed_status and status == S.PROCESSED:
        sub.processed_by, sub.processed_at = user, now
    sub.save()
    after = {"status": sub.status, "feedback": sub.feedback, "internal_notes": sub.internal_notes,
             "sales_invoice": sub.sales_invoice.number if sub.sales_invoice_id else None}
    audit.record(sub.organization, user, sub, audit.diff(before, after),
                 reason=sub.feedback if changed_status and status == S.REJECTED else "")
    if changed_status and status in (S.PROCESSED, S.REJECTED) and sub.submitted_by_id and sub.submitted_by_id != user.id:
        text = (f"Invoice {sub.invoice_number} was rejected: {sub.feedback}" if status == S.REJECTED
                else f"Invoice {sub.invoice_number} was processed")
        notify(sub, [sub.submitted_by], text)
    return sub


def reviewable(org, membership):
    """Submissions this reviewer may act on (organization, then branch limits)."""
    qs = InvoiceSubmission.objects.filter(organization=org)
    scope = review_scope(membership)
    return qs if scope is None else qs.filter(branch_id__in=scope)


def link_created_invoice(org, user, membership, submission_id, doc):
    """Called inside the same transaction that posted `doc`: mark the submission processed and link the invoice.

    Any problem raises, which rolls the invoice back too: there is never an invoice without its link, or the reverse."""
    if not perms.has(membership, "sales_submissions", perms.EDIT):
        raise Forbidden("Processing a submission needs access to Sales submissions.", "forbidden")
    if not str(submission_id).isdigit() or not reviewable(org, membership).filter(pk=submission_id).exists():
        raise DomainError("Submission not found.", "submission_not_found")
    sub = InvoiceSubmission.objects.select_for_update().get(pk=submission_id)
    if sub.status in (S.PROCESSED, S.REJECTED) or sub.sales_invoice_id:
        raise DomainError("This submission has already been processed or rejected.", "already_processed")
    if sub.customer_id and sub.customer_id != doc.party_id:
        raise DomainError("The invoice must be for the customer on the submission.", "customer_mismatch")
    if sub.amount is not None and sub.amount != doc.total:
        raise DomainError(f"The invoice total ({doc.total}) must equal the submitted amount ({sub.amount}). "
                          "Adjust the lines or the tax so they match, or reject the submission.", "amount_mismatch")
    return review(sub, user, status=S.PROCESSED, sales_invoice=doc, set_invoice=True)


def invoice_tax(org, amount):
    """Split a submitted amount (the invoice total, tax included) using the organization's configured default tax rate.

    Returns (unit_price, tax_rate). Refuses unless exactly one active default tax rate is configured, and unless the split
    reproduces the submitted amount to the cent: an invoice that does not match what the salesperson invoiced is never created."""
    from apps.core.money import line_amounts
    from apps.taxes.models import TaxRate

    defaults = list(TaxRate.objects.filter(organization=org, is_default=True, is_active=True))
    if not defaults:
        raise DomainError("No default tax rate is configured. Set one in Settings → Tax rates (use a 0% rate if the business is not "
                          "charging tax), then process the submission again.", "tax_not_configured")
    if len(defaults) > 1:
        raise DomainError("More than one default tax rate is configured, so the tax treatment is ambiguous. Keep a single default "
                          "in Settings → Tax rates.", "tax_ambiguous")
    rate = defaults[0].rate
    net = (amount / (1 + rate / Decimal(100))).quantize(Decimal("0.01"))
    for candidate in (net, net - Decimal("0.01"), net + Decimal("0.01")):
        if line_amounts(1, candidate, rate)[2] == amount:
            return candidate, rate
    raise DomainError(f"The amount {amount} cannot be split into a net price and {rate}% tax that add up exactly. "
                      "Reject the submission or enter the invoice manually.", "tax_split_failed")


def process(org, user, membership, submission_id):
    """Create and post the sales invoice for a submission, link it, and mark the submission processed: one transaction.

    One generic line for the submitted amount (tax-inclusive), the organization's default tax rate, today's date, booked to the
    organization's configured default income account. Anything missing or wrong raises and rolls everything back."""
    from apps.ledger import income
    from apps.sales import services as sales_services

    if not (perms.has(membership, "sales_submissions", perms.EDIT) and perms.has(membership, "sales_invoices", perms.CREATE)):
        raise Forbidden("Processing needs access to Sales submissions and permission to create sales invoices.", "forbidden")
    if not str(submission_id).isdigit() or not reviewable(org, membership).filter(pk=submission_id).exists():
        raise DomainError("Submission not found.", "submission_not_found")
    with transaction.atomic():
        sub = InvoiceSubmission.objects.select_for_update().select_related("customer", "branch").get(pk=submission_id)
        if sub.status in (S.PROCESSED, S.REJECTED) or sub.sales_invoice_id:
            raise DomainError("This submission has already been processed or rejected.", "already_processed")
        if sub.customer_id is None or sub.amount is None:
            raise DomainError("This older submission has no customer or amount, so it cannot be processed automatically. "
                              "Reject it or create the invoice manually.", "submission_incomplete")
        account = getattr(org, "default_income_account", None)
        if account is None or not income.is_eligible(org, account):
            raise DomainError("Set the default income account first (Settings → Organization → Default income account), "
                              "then process the submission again.", "income_account_not_configured")
        if not sub.customer.is_active:
            raise DomainError("The customer on this submission is inactive. Reactivate the customer first.", "invalid_customer")
        unit_price, rate = invoice_tax(org, sub.amount)
        item = {"description": f"Sales invoice {sub.invoice_number}", "quantity": Decimal("1"), "unit_price": unit_price,
                "tax_rate": rate, "income_account": account}
        narration = f"Sales submission: manual invoice {sub.invoice_number}"[:250]
        doc, _ = sales_services.create_document(org, user, kind="invoice", party=sub.customer, date=timezone.localdate(), items=[item],
                                                branch=sub.branch, narration=narration, idempotency_key=f"submission-{sub.pk}")
        if doc.total != sub.amount:
            raise DomainError("The invoice total does not match the submitted amount.", "amount_mismatch")
        return review(sub, user, status=S.PROCESSED, sales_invoice=doc, set_invoice=True)
