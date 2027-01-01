"""Keeps the user_packages table (which user has which package) in step with subscriptions and memberships."""
from apps.organizations.models import Membership, Organization

from . import access
from .models import Plan, Subscription, UserPackage


def sync(organization_id):
    org = Organization.objects.filter(pk=organization_id).first()
    if org is None:
        return
    sub = Subscription.objects.select_related("plan").filter(organization=org).first()
    if sub is None and not org.self_registered:
        return  # no package: an unrestricted organization
    if sub is not None:
        row = {"package": sub.plan.name + (" + E-Invoicing" if sub.einvoicing_addon else ""), "billing_period": sub.billing_period, "status": access.effective_status(sub),
               "valid_until": sub.current_period_end}
    else:
        plan = Plan.objects.filter(code=org.requested_plan).first()
        name = (plan.name if plan else org.requested_plan) + (" + E-Invoicing" if org.requested_einvoicing else "")
        row = {"package": name, "billing_period": org.requested_billing_period,
               "status": "awaiting_payment", "valid_until": None}
    members = list(Membership.objects.filter(organization=org, is_active=True).select_related("user"))
    UserPackage.objects.filter(organization=org).exclude(user_id__in=[m.user_id for m in members]).delete()
    for m in members:
        UserPackage.objects.update_or_create(user=m.user, organization=org, defaults={
            **row, "username": m.user.get_username(), "email": m.user.email, "organization_name": org.name, "role": m.role})
