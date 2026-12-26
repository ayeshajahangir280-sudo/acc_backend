"""E-invoicing records. Nothing here posts to the books: these rows track what happened to an invoice AFTER it was posted,
across the corners of the UAE model (our software -> seller's ASP -> buyer's ASP -> buyer, with tax data reported to the FTA)."""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import OrgOwned


class EInvoiceSettings(OrgOwned):
    """One row per organization (= legal entity). Never shared, never copied between organizations."""

    class Environment(models.TextChoices):
        SANDBOX = "sandbox", "Sandbox"
        PRODUCTION = "production", "Production"

    class Status(models.TextChoices):
        NOT_CONFIGURED = "not_configured", "Not configured"
        CONFIGURED = "configured", "Configured"
        TESTED = "tested", "Tested"
        ACTIVE = "active", "Active"

    provider = models.CharField(max_length=40, blank=True)  # code of a supported ASP adapter (see providers.py)
    environment = models.CharField(max_length=12, choices=Environment.choices, default=Environment.SANDBOX)
    api_base_url = models.URLField(blank=True)
    credentials_enc = models.TextField(blank=True)  # encrypted JSON; never returned by the API
    # Company tax profile (stage 2)
    legal_name = models.CharField(max_length=200, blank=True)
    legal_entity_type = models.CharField(max_length=60, blank=True)
    trade_licence_no = models.CharField(max_length=60, blank=True)
    licence_authority = models.CharField(max_length=120, blank=True)
    trn = models.CharField(max_length=20, blank=True)  # TRN / TIN of THIS entity
    address_line = models.CharField(max_length=300, blank=True)
    city = models.CharField(max_length=80, blank=True)
    emirate = models.CharField(max_length=40, blank=True)
    country = models.CharField(max_length=2, default="AE")
    # Peppol (stage 4): registered by the ASP for this entity
    peppol_scheme = models.CharField(max_length=8, blank=True)
    peppol_participant_id = models.CharField(max_length=60, blank=True)
    integration_status = models.CharField(max_length=16, choices=Status.choices, default=Status.NOT_CONFIGURED)
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_test_ok = models.BooleanField(null=True, blank=True)
    last_test_message = models.CharField(max_length=300, blank=True)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    activated_at = models.DateTimeField(null=True, blank=True)
    activated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["organization"], name="uniq_einvoice_settings_org"),
            # A TRN or Peppol participant belongs to exactly one legal entity: never reused for another subscriber.
            models.UniqueConstraint(fields=["trn"], condition=~Q(trn=""), name="uniq_einvoice_trn"),
            models.UniqueConstraint(fields=["peppol_scheme", "peppol_participant_id"], condition=~Q(peppol_participant_id=""),
                                    name="uniq_einvoice_peppol_id"),
        ]


class OnboardingStage(OrgOwned):
    """The seven onboarding stages; stages 3-4 are carried out outside the software and recorded here."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        DONE = "done", "Done"

    stage = models.PositiveSmallIntegerField()  # 1..7
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    note = models.CharField(max_length=300, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["stage"]
        constraints = [models.UniqueConstraint(fields=["organization", "stage"], name="uniq_onboarding_stage")]


class EInvoice(OrgOwned):
    class Direction(models.TextChoices):
        OUT = "out", "Outgoing (sales)"
        IN = "in", "Incoming (purchase)"

    class Kind(models.TextChoices):
        INVOICE = "invoice", "Invoice"
        CREDIT_NOTE = "credit_note", "Credit note"

    class Status(models.TextChoices):
        QUEUED = "queued", "Pending transmission"
        TRANSMITTING = "transmitting", "Transmitting"
        SENT = "sent", "Sent to ASP"
        DELIVERED = "delivered", "Delivered"
        REPORTED = "reported", "Reported to FTA"
        REJECTED = "rejected", "Rejected"
        FAILED = "failed", "Failed"
        RECEIVED = "received", "Received"

    class Leg(models.TextChoices):  # status of one leg: ASP transmission, buyer delivery, FTA tax reporting
        NA = "na", "Not applicable"
        PENDING = "pending", "Pending"
        OK = "ok", "Done"
        REJECTED = "rejected", "Rejected"
        FAILED = "failed", "Failed"

    direction = models.CharField(max_length=3, choices=Direction.choices)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.INVOICE)
    number = models.CharField(max_length=64)
    issue_date = models.DateField()
    branch = models.ForeignKey("organizations.Branch", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    counterparty = models.CharField(max_length=200)  # customer (out) or supplier (in)
    counterparty_party = models.ForeignKey("parties.Party", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    currency = models.CharField(max_length=3)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    source_type = models.CharField(max_length=20, blank=True)  # "sales_invoice" for outgoing documents
    source_id = models.PositiveBigIntegerField(null=True, blank=True)
    xml = models.TextField(blank=True)
    xml_sha256 = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.QUEUED)
    asp_status = models.CharField(max_length=10, choices=Leg.choices, default=Leg.PENDING)
    delivery_status = models.CharField(max_length=10, choices=Leg.choices, default=Leg.PENDING)
    fta_status = models.CharField(max_length=10, choices=Leg.choices, default=Leg.PENDING)
    error_code = models.CharField(max_length=60, blank=True)
    error_message = models.CharField(max_length=500, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    external_id = models.CharField(max_length=120, blank=True)  # the ASP's reference
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            # Duplicate prevention: one e-invoice per counterparty, document number and direction, and one per source document.
            models.UniqueConstraint(fields=["organization", "direction", "counterparty", "number"], name="uniq_einvoice_number"),
            models.UniqueConstraint(fields=["organization", "source_type", "source_id"], condition=Q(source_id__isnull=False),
                                    name="uniq_einvoice_source"),
        ]
        indexes = [models.Index(fields=["organization", "status", "-created_at"]), models.Index(fields=["status", "next_retry_at"])]

    def __str__(self):
        return self.number


class EInvoiceEvent(OrgOwned):
    """Append-only status history of one e-invoice."""

    einvoice = models.ForeignKey(EInvoice, on_delete=models.CASCADE, related_name="events")
    leg = models.CharField(max_length=10)  # system | asp | delivery | fta
    status = models.CharField(max_length=14)
    message = models.CharField(max_length=500, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["id"]
