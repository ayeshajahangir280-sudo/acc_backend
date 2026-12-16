"""The only place submissions change. Nothing here imports a posting service: a submission never affects the books."""
import os

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core import audit, perms
from apps.core.errors import DomainError
from apps.organizations.access import scope_for_membership
from apps.organizations.models import Branch, Membership

from .models import InvoiceSubmission, Notification, number_key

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


def submit(org, user, *, invoice_number, upload, notes="", branch=None):
    number = " ".join(str(invoice_number or "").split())
    if not number:
        raise DomainError("Enter the invoice number.", "invoice_number_required")
    if len(number) > 64:
        raise DomainError("The invoice number is too long (64 characters at most).", "invoice_number_too_long")
    ext, ctype = inspect_upload(upload)
    key = number_key(number)
    if InvoiceSubmission.objects.filter(organization=org, number_key=key).exclude(status=S.REJECTED).exists():
        raise _duplicate()
    original_name = os.path.basename(upload.name or f"invoice.{ext}")[-200:]
    sub = InvoiceSubmission(organization=org, branch=branch, invoice_number=number, number_key=key, notes=str(notes or "")[:1000],
                            file_name=original_name, content_type=ctype, size=upload.size, submitted_by=user)
    sub.file.save(f"upload.{ext}", upload, save=False)
    try:
        with transaction.atomic():
            sub.save()
            audit.record(org, user, sub, {"status": [None, S.PENDING]})
            notify(sub, reviewers(org, sub.branch_id, user.id), f"New invoice {number} submitted by {user.get_username()}")
    except IntegrityError:  # two people submitting the same number at the same moment
        sub.file.delete(save=False)
        raise _duplicate()
    return sub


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
