"""Plans and organization subscriptions. Separate from accounting: nothing here posts to the books.

An organization WITHOUT a Subscription row is unrestricted (every existing organization starts that way), so introducing plans
never removes anyone's current access. Restrictions apply only to organizations a platform administrator has put on a plan."""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import OrgOwned, TimeStamped

# feature key -> label. Which application modules each unlocks is in access.py (code, not data: it follows the permission table).
FEATURES = {
    "basic_invoicing": "Basic invoicing",
    "customer_records": "Customer records",
    "einvoicing": "E-invoicing integration",
    "full_accounting": "Full accounting",
    "vat_reports": "VAT reports",
    "purchases": "Purchase management",
    "inventory": "Inventory",
    "advanced_reports": "Advanced reports",
    "multiple_users": "Multiple users",
    "priority_support": "Priority support",
}


class Plan(TimeStamped):
    class Pricing(models.TextChoices):
        PROPOSED = "proposed", "Proposed (illustrative)"
        CONFIRMED = "confirmed", "Confirmed"

    code = models.SlugField(max_length=30, unique=True)
    name = models.CharField(max_length=60)
    description = models.CharField(max_length=300, blank=True)
    currency = models.CharField(max_length=3, default="AED")
    monthly_price = models.DecimalField(max_digits=10, decimal_places=2)
    annual_price = models.DecimalField(max_digits=10, decimal_places=2)
    features = models.JSONField(default=list)  # keys of FEATURES
    max_invoices_per_month = models.PositiveIntegerField(null=True, blank=True)  # null = unlimited
    max_users = models.PositiveIntegerField(null=True, blank=True)  # null = unlimited
    pricing_status = models.CharField(max_length=10, choices=Pricing.choices, default=Pricing.PROPOSED)
    is_active = models.BooleanField(default=True)  # inactive plans cannot be assigned; existing subscribers keep them
    sort_order = models.PositiveSmallIntegerField(default=0)  # tier order: higher = bigger plan (decides upgrade vs downgrade)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.name


class Subscription(OrgOwned):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        GRACE = "grace", "Grace period"
        EXPIRED = "expired", "Expired"
        SUSPENDED = "suspended", "Suspended"
        CANCELLED = "cancelled", "Cancelled"

    class Period(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        ANNUAL = "annual", "Annual"

    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    billing_period = models.CharField(max_length=8, choices=Period.choices, default=Period.MONTHLY)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)  # stored; the effective one is computed from dates
    started_on = models.DateField()
    current_period_start = models.DateField()
    current_period_end = models.DateField()  # last day covered
    grace_days = models.PositiveSmallIntegerField(default=7)
    price = models.DecimalField(max_digits=10, decimal_places=2)  # snapshot at assignment / renewal: later plan price changes do not reprice it
    currency = models.CharField(max_length=3, default="AED")
    notes = models.CharField(max_length=300, blank=True)
    is_trial = models.BooleanField(default=False)  # an administrator-authorised trial: no payment yet; a recorded payment ends the trial status
    # Payment readiness only. Nothing in the software charges anyone; these are filled by a future payment integration.
    payment_provider = models.CharField(max_length=30, blank=True)
    external_customer_id = models.CharField(max_length=120, blank=True)
    external_subscription_id = models.CharField(max_length=120, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_subscription_org")]


class SubscriptionEvent(OrgOwned):
    """Append-only subscription history."""

    action = models.CharField(max_length=20)  # assigned | upgraded | downgraded | renewed | period_changed | status_changed | expired | grace
    from_plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    to_plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    detail = models.JSONField(default=dict, blank=True)
    note = models.CharField(max_length=300, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-id"]


class SubscriptionPayment(OrgOwned):
    """A payment an administrator recorded by hand (bank transfer, cash, cheque...). The software takes no payments itself."""

    subscription = models.ForeignKey(Subscription, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default="AED")
    method = models.CharField(max_length=30, blank=True)
    reference = models.CharField(max_length=120, blank=True)
    paid_on = models.DateField()
    period_start = models.DateField()
    period_end = models.DateField()  # the subscription was valid through this day after the payment
    note = models.CharField(max_length=300, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-paid_on", "-id"]
        constraints = [models.UniqueConstraint(fields=["organization", "reference"], condition=~Q(reference=""), name="uniq_payment_reference")]
