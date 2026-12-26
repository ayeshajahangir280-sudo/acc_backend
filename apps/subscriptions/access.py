"""Backend enforcement: which modules a plan unlocks, and what an expired subscription may still do."""
from django.utils import timezone

from apps.core.errors import Forbidden

from .models import Subscription

# module (apps.core.perms) -> feature a plan must include. Modules not listed (dashboard, settings, users) are always available.
MODULE_FEATURE = {
    **{m: "basic_invoicing" for m in ("sales_invoices", "sales_returns", "receipts", "customer_credits", "quotes", "sales_orders",
                                       "submit_invoices", "sales_submissions")},
    "contacts": "customer_records",
    "einvoicing": "einvoicing",
    **{m: "full_accounting" for m in ("chart_of_accounts", "ledger", "banking")},
    **{m: "purchases" for m in ("purchase_orders", "purchase_invoices", "purchase_returns", "payments", "supplier_credits", "expenses")},
    "inventory": "inventory",
}
# the single "reports" module is split by report
REPORT_FEATURE = {"TrialBalanceView": "full_accounting", "ProfitLossView": "full_accounting", "BalanceSheetView": "full_accounting",
                  "VatSummaryView": "vat_reports", "VatReturnView": "vat_reports",
                  "AgingView": "advanced_reports", "VendorReportView": "advanced_reports", "SalesSummaryView": "advanced_reports"}
SAFE = {"GET", "HEAD", "OPTIONS"}


def current(org):
    return Subscription.objects.select_related("plan").filter(organization=org).first()


def effective_status(sub, today=None):
    """Computed from the dates, so enforcement never depends on a scheduler having run."""
    today = today or timezone.localdate()
    if sub.status in ("suspended", "cancelled"):
        return sub.status
    if today <= sub.current_period_end:
        return "active"
    from datetime import timedelta

    return "grace" if today <= sub.current_period_end + timedelta(days=sub.grace_days) else "expired"


def feature_for(module, view_name):
    if module == "reports":
        return REPORT_FEATURE.get(view_name, "advanced_reports")
    return MODULE_FEATURE.get(module)


def check(request, view, need):
    """Called by IsOrgMember after the role / permission check has passed. Raises Forbidden with a specific code."""
    sub = current(request.organization)
    if sub is None and request.organization.self_registered:
        raise Forbidden("This organization has no active subscription yet. Your administrator activates it once a plan is paid or a trial is authorised.",
                        "subscription_required")
    if sub is None:
        return  # no subscription: unrestricted (every existing organization)
    state = effective_status(sub)
    if state not in ("active", "grace") and request.method not in SAFE:
        raise Forbidden(f"This organization's subscription is {state}. Data is read-only until it is renewed.", "subscription_inactive")
    if need is None:
        return
    modules = need[0] if isinstance(need[0], tuple) else (need[0],)
    wanted = {feature_for(m, type(view).__name__) for m in modules}
    if None in wanted:
        return
    have = set(sub.plan.features or [])
    if not (wanted & have):
        from .models import FEATURES

        names = " or ".join(FEATURES.get(f, f) for f in sorted(wanted))
        raise Forbidden(f"Your {sub.plan.name} plan does not include {names}. Upgrade the plan to use it.", "plan_feature_required")


def assert_can_write(org, feature=None):
    """For writes that do not pass through the request permission class (scheduled jobs, organization-level actions)."""
    sub = current(org)
    if sub is None and org.self_registered:
        raise Forbidden("This organization has no active subscription yet.", "subscription_required")
    if sub is None:
        return
    state = effective_status(sub)
    if state not in ("active", "grace"):
        raise Forbidden(f"This organization's subscription is {state}. Data is read-only until it is renewed.", "subscription_inactive")
    if feature and feature not in (sub.plan.features or []):
        from .models import FEATURES

        raise Forbidden(f"Your {sub.plan.name} plan does not include {FEATURES.get(feature, feature)}.", "plan_feature_required")
