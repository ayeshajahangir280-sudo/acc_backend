"""Invoices prepared outside the system, handed to accounting as a number plus a photo / PDF.

A submission is NOT an accounting document: nothing here posts a journal, touches stock, tax or a customer balance.
Accounting enters the real invoice by hand and may link it here afterwards.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import OrgOwned, TimeStamped


def number_key(value):
    """Duplicate matching: surrounding / repeated whitespace and letter case do not matter."""
    return " ".join(str(value or "").split()).casefold()


def upload_to(instance, filename):
    # Random name: nothing about the organization, the person or their file name is guessable from the storage path.
    ext = filename.rsplit(".", 1)[-1].lower()
    return f"submissions/org{instance.organization_id}/{uuid.uuid4().hex}.{ext}"


class InvoiceSubmission(OrgOwned):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        IN_REVIEW = "in_review", "In review"
        PROCESSED = "processed", "Processed"
        REJECTED = "rejected", "Rejected"

    branch = models.ForeignKey("organizations.Branch", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    invoice_number = models.CharField(max_length=64)
    number_key = models.CharField(max_length=128)
    notes = models.CharField(max_length=1000, blank=True)
    file = models.FileField(upload_to=upload_to, max_length=200)
    file_name = models.CharField(max_length=200)  # the uploader's name, for display only
    content_type = models.CharField(max_length=40)
    size = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    feedback = models.CharField(max_length=500, blank=True)  # shown to the salesperson (the reason, when rejected)
    internal_notes = models.TextField(max_length=2000, blank=True)  # accounting only
    # Added with number allocation. Null on submissions made before it existed (and for people with no allocated range).
    customer = models.ForeignKey("parties.Party", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    processed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    processed_at = models.DateTimeField(null=True, blank=True)
    sales_invoice = models.ForeignKey("sales.SalesInvoice", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            # One live submission per number and organization. A rejected one frees the number for the corrected version.
            models.UniqueConstraint(fields=["organization", "number_key"], condition=~Q(status="rejected"),
                                    name="uniq_live_submission_number"),
        ]
        indexes = [models.Index(fields=["organization", "status", "-created_at"]),
                   models.Index(fields=["organization", "submitted_by", "-created_at"])]

    def __str__(self):
        return self.invoice_number


class Notification(TimeStamped):
    """In-app message for one person about one submission."""

    organization = models.ForeignKey("organizations.Organization", on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    submission = models.ForeignKey(InvoiceSubmission, on_delete=models.CASCADE, related_name="notifications")
    message = models.CharField(max_length=300)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [models.Index(fields=["organization", "user", "read_at"])]


class InvoiceNumberRange(OrgOwned):
    """A block of invoice numbers handed to one salesperson. Numbers are used strictly in order: `next_no` only moves forward,
    and only when a submission (or a cancellation) actually claims the number."""

    salesperson = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    start_no = models.PositiveBigIntegerField()
    end_no = models.PositiveBigIntegerField()
    next_no = models.PositiveBigIntegerField()  # the next number to hand out; end_no + 1 once the range is used up
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["start_no"]
        constraints = [
            models.CheckConstraint(condition=Q(start_no__lte=models.F("end_no")), name="range_start_le_end"),
            models.CheckConstraint(condition=Q(next_no__gte=models.F("start_no")) & Q(next_no__lte=models.F("end_no") + 1),
                                   name="range_next_in_bounds"),
        ]
        indexes = [models.Index(fields=["organization", "salesperson"])]

    def __str__(self):
        return f"{self.start_no}-{self.end_no}"


class InvoiceNumberUse(OrgOwned):
    """One row for every number that has left the pool, forever: submitted or cancelled. The unique constraint is the
    database-level guarantee that a number is never handed out twice, whatever the application does."""

    class Kind(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        CANCELLED = "cancelled", "Cancelled"

    number_range = models.ForeignKey(InvoiceNumberRange, on_delete=models.PROTECT, related_name="uses")
    number = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=10, choices=Kind.choices)
    submission = models.ForeignKey(InvoiceSubmission, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=300, blank=True)  # why it was cancelled
    used_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["number"]
        constraints = [models.UniqueConstraint(fields=["organization", "number"], name="uniq_invoice_number_use")]
        indexes = [models.Index(fields=["number_range", "number"])]

    def __str__(self):
        return str(self.number)
