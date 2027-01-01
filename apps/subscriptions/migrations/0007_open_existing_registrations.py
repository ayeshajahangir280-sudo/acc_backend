"""One-off, for people who registered while an administrator had to approve them.

- Pending accounts and organizations become approved (rejected ones stay rejected).
- Each earlier self-registration with no subscription gets the package it chose, for one billing period from today. No payment
  is recorded; when the period ends the owner pays through Stripe like anyone else.
- The user_packages table is filled in."""
from django.db import migrations
from django.utils import timezone


def open_existing(apps, schema_editor):
    from apps.subscriptions.services import add_period

    Organization = apps.get_model("organizations", "Organization")
    Membership = apps.get_model("organizations", "Membership")
    AccountApproval = apps.get_model("administration", "AccountApproval")
    Plan = apps.get_model("subscriptions", "Plan")
    Subscription = apps.get_model("subscriptions", "Subscription")
    Event = apps.get_model("subscriptions", "SubscriptionEvent")
    UserPackage = apps.get_model("subscriptions", "UserPackage")

    AccountApproval.objects.filter(status="pending").update(status="approved")
    Organization.objects.filter(approval_status="pending").update(approval_status="approved")
    today = timezone.localdate()
    subscribed = Subscription.objects.values_list("organization_id", flat=True)
    for org in Organization.objects.filter(self_registered=True, approval_status="approved").exclude(pk__in=list(subscribed)):
        plan = Plan.objects.filter(code=org.requested_plan).first()
        if plan is None:
            continue  # nothing chosen: they pick and pay for a package after signing in
        period = "annual" if org.requested_billing_period == "annual" else "monthly"
        Subscription.objects.create(organization=org, plan=plan, billing_period=period, started_on=today, current_period_start=today,
                                    current_period_end=add_period(today, period), currency=plan.currency,
                                    price=plan.annual_price if period == "annual" else plan.monthly_price,
                                    notes="Registered before online payment: opened without a recorded payment.")
        Event.objects.create(organization=org, action="assigned", to_plan=plan, note="Registered before online payment")

    for sub in Subscription.objects.select_related("plan", "organization"):
        for m in Membership.objects.filter(organization=sub.organization, is_active=True).select_related("user"):
            UserPackage.objects.update_or_create(user=m.user, organization=sub.organization, defaults=dict(
                username=m.user.username, email=m.user.email, organization_name=sub.organization.name, role=m.role,
                package=sub.plan.name, billing_period=sub.billing_period, status=sub.status, valid_until=sub.current_period_end))


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0006_user_packages"), ("organizations", "0015_organization_requested_billing_period_and_more"),
                    ("administration", "0002_adminauditlog")]
    operations = [migrations.RunPython(open_existing, migrations.RunPython.noop)]
