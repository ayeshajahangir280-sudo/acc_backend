from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.errors import DomainError
from apps.organizations.models import Membership, Organization

from . import access, audit, services
from .access import IsPlatformAdmin
from .models import AccountApproval, AdminAuditLog

User = get_user_model()


def _org(pk):
    org = Organization.objects.filter(pk=pk).first() if str(pk).isdigit() else None
    if org is None:
        raise DomainError("Organization not found.", "org_not_found")
    return org


def _user(pk):
    u = User.objects.filter(pk=pk).first() if str(pk).isdigit() else None
    if u is None:
        raise DomainError("User not found.", "user_not_found")
    return u


def _fresh(org):
    return Organization.objects.prefetch_related("memberships__user").get(pk=org.pk)


def parse_payment(d):
    """A payment received outside the software: amount, date, method, reference."""
    try:
        amount = Decimal(str(d.get("amount")))
        paid_on = date.fromisoformat(str(d.get("paid_on")))
    except (InvalidOperation, ValueError, TypeError):
        raise DomainError("Enter the amount and the date paid.", "invalid_payment")
    if amount <= 0:
        raise DomainError("The amount must be more than zero.", "invalid_payment")
    return {"amount": amount, "paid_on": paid_on, "method": str(d.get("method", ""))[:30], "reference": str(d.get("reference", ""))[:120],
            "note": str(d.get("note", ""))[:300]}


def org_row(o):
    """Approval, subscription validity and payment are three different facts and are reported separately."""
    from apps.subscriptions import access as sub_access
    from apps.subscriptions.models import Plan, Subscription, SubscriptionPayment

    owner = next((m.user for m in o.memberships.all() if m.role == "owner"), None)
    sub = Subscription.objects.select_related("plan").filter(organization=o).first()
    pay = SubscriptionPayment.objects.filter(organization=o).first()
    req = Plan.objects.filter(code=o.requested_plan).first() if o.requested_plan else None
    extra = Plan.objects.filter(code="einvoicing").first() if o.requested_einvoicing else None
    annual = o.requested_billing_period == "annual"
    req_price = sum((p.annual_price if annual else p.monthly_price) for p in (req, extra) if p) if req else None
    from apps.einvoicing.models import EInvoiceSettings
    from apps.einvoicing.services import PROFILE_FIELDS

    cfg = EInvoiceSettings.objects.filter(organization=o).first()
    return {"owner_name": owner.get_full_name() if owner else "",
            "tax_profile": {f: getattr(cfg, f) if cfg else "" for f in PROFILE_FIELDS},
            "einvoicing_status": cfg.integration_status if cfg else "",
            "id": o.id, "name": o.name, "legal_name": o.legal_name, "base_currency": o.base_currency, "is_active": o.is_active,
            "approval_status": o.approval_status, "approval_note": o.approval_note, "decided_at": o.approval_decided_at, "created_at": o.created_at,
            "requested_plan": o.requested_plan, "requested_plan_name": (req.name + (" + E-Invoicing" if extra else "")) if req else "",
            "requested_einvoicing": o.requested_einvoicing,
            "requested_plan_price": str(req_price) if req else "",
            "requested_plan_confirmed": bool(req and req.pricing_status == "confirmed"),
            "requested_billing_period": o.requested_billing_period, "self_registered": o.self_registered,
            "subscription": ({"plan": sub.plan.name, "status": sub_access.effective_status(sub), "is_trial": sub.is_trial,
                              "valid_until": sub.current_period_end, "billing_period": sub.billing_period} if sub else None),
            "last_payment": ({"amount": str(pay.amount), "currency": pay.currency, "paid_on": pay.paid_on, "reference": pay.reference} if pay else None),
            "activation_pending": bool(o.self_registered and sub is None),
            "owner": owner.username if owner else None, "owner_email": owner.email if owner else None,
            "members": sum(1 for m in o.memberships.all() if m.is_active)}


def user_row(u):
    return {"id": u.id, "username": u.username, "email": u.email, "full_name": u.get_full_name(), "is_active": u.is_active,
            "approval_status": access.account_status(u), "approval_note": getattr(getattr(u, "approval", None), "note", ""),
            "is_admin": access.is_platform_admin(u), "date_joined": u.date_joined, "has_password": u.has_usable_password(),
            "organizations": [{"id": m.organization_id, "name": m.organization.name, "role": m.role, "active": m.is_active}
                              for m in u.memberships.all()]}


class OrganizationAdminViewSet(viewsets.ViewSet):
    """Platform administrators: every organization, with approval. Organization owners cannot reach this."""

    permission_classes = [IsPlatformAdmin]

    def list(self, request):
        qs = Organization.objects.prefetch_related("memberships__user").order_by("-created_at")
        st = request.query_params.get("status")
        if st:
            qs = qs.filter(approval_status=st)
        q = request.query_params.get("q")
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(memberships__user__username__icontains=q)).distinct()
        return Response([org_row(o) for o in qs])

    def create(self, request):
        d = request.data
        org, owner, created = services.create_organization_for(request.user, name=d.get("name"), owner=d.get("owner") or {},
                                                               base_currency=d.get("base_currency", "AED"), legal_name=d.get("legal_name", ""),
                                                               plan=d.get("plan", ""), billing_period=d.get("billing_period", "monthly"))
        audit.log(request, "organization_created", target_type="organization", target_id=org.id, target_label=org.name, owner=owner.username,
                  new_owner_account=created, plan=d.get("plan", ""))
        out = org_row(_fresh(org))
        if created:
            out["owner_setup"] = services.setup_link(request, owner, org.name)
        return Response(out, status=201)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        d = request.data
        payment = parse_payment(d["payment"]) if d.get("payment") else None
        trial = d.get("trial_days") or None
        org = services.approve_organization(_org(pk), request.user, plan=d.get("plan", ""), billing_period=d.get("billing_period", ""),
                                            note=d.get("note", ""), payment=payment, trial_days=trial)
        audit.log(request, "organization_approved", target_type="organization", target_id=org.id, target_label=org.name, plan=d.get("plan", ""),
                  payment_amount=payment["amount"] if payment else "", payment_reference=payment["reference"] if payment else "", trial_days=trial or "",
                  note=d.get("note", ""))
        return Response(org_row(_fresh(org)))

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        org = services.reject_organization(_org(pk), request.user, request.data.get("reason", ""))
        audit.log(request, "organization_rejected", target_type="organization", target_id=org.id, target_label=org.name, reason=org.approval_note)
        return Response(org_row(_fresh(org)))

    @action(detail=True, methods=["get"])
    def einvoicing(self, request, pk=None):
        """E-invoicing registration is carried out by the platform team, from the details the business gave when it signed up."""
        from apps.einvoicing.views import settings_state

        return Response(settings_state(_org(pk)))

    @action(detail=True, methods=["post"], url_path=r"einvoicing/(?P<op>[^/.]+)")
    def einvoicing_step(self, request, pk=None, op=None):
        from apps.einvoicing.views import SETTINGS_ACTIONS, settings_action, settings_state

        if op not in SETTINGS_ACTIONS:
            raise DomainError("Unknown e-invoicing action.", "invalid_action")
        org = _org(pk)
        settings_action(org, request.user, op, request.data)
        audit.log(request, "einvoicing_" + op.replace("-", "_"), target_type="organization", target_id=org.id, target_label=org.name)
        return Response(settings_state(org))

    @action(detail=True, methods=["get", "post"])
    def members(self, request, pk=None):
        org = _org(pk)
        if request.method == "POST":
            d = request.data
            user, m, created = services.create_user_for(request.user, username=d.get("username", ""), email=d.get("email", ""), full_name=d.get("full_name", ""),
                                                        organization=org, role=d.get("role") or "accountant", branch=d.get("branch"), user_ref=d.get("user", ""))
            audit.log(request, "user_added_to_organization", target_type="organization", target_id=org.id, target_label=org.name, user=user.username,
                      role=m.role if m else "", new_account=created)
            out = {"user": user_row(user), "membership": m.id if m else None}
            if created:
                out["setup"] = services.setup_link(request, user, org.name)
            return Response(out, status=201)
        ms = Membership.objects.filter(organization=org).select_related("user").order_by("id")
        return Response([{"id": m.id, "user": m.user_id, "username": m.user.username, "email": m.user.email, "role": m.role, "is_active": m.is_active} for m in ms])


class UserAdminViewSet(viewsets.ViewSet):
    permission_classes = [IsPlatformAdmin]

    def list(self, request):
        qs = User.objects.select_related("approval", "platform_admin").prefetch_related("memberships__organization").order_by("-date_joined")
        st = request.query_params.get("status")
        rows = [user_row(u) for u in qs]
        if st:
            rows = [r for r in rows if r["approval_status"] == st]
        return Response(rows)

    def create(self, request):
        d = request.data
        org = _org(d["organization"]) if d.get("organization") else None
        user, m, created = services.create_user_for(request.user, username=d.get("username", ""), email=d.get("email", ""), full_name=d.get("full_name", ""),
                                                    organization=org, role=d.get("role") or "accountant", branch=d.get("branch"))
        audit.log(request, "user_created", target_type="user", target_id=user.id, target_label=user.username,
                  organization=org.name if org else "", role=m.role if m else "")
        out = user_row(user)
        out["setup"] = services.setup_link(request, user, org.name if org else "")
        return Response(out, status=201)

    @action(detail=True, methods=["post"], url_path="setup-link")
    def setup_link(self, request, pk=None):
        """A fresh one-time password-setup link (the previous one stops working). Not for administrators or accounts that work for other people."""
        u = _user(pk)
        if not u.is_active or access.account_status(u) != "approved":
            raise DomainError("That account cannot sign in.", "account_disabled")
        if access.is_platform_admin(u) and u.pk != request.user.pk and not (access.main_admin() and request.user.pk == access.main_admin().pk):
            raise DomainError("Only the main administrator can issue a password link for another administrator.", "admin_protected")
        audit.log(request, "password_link_issued", target_type="user", target_id=u.id, target_label=u.username)
        return Response(services.setup_link(request, u))

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        u = _user(pk)
        services.approve_user(u, request.user, request.data.get("note", ""))
        audit.log(request, "user_approved", target_type="user", target_id=u.id, target_label=u.username)
        return Response(user_row(User.objects.get(pk=u.pk)))

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        u = _user(pk)
        services.reject_user(u, request.user, request.data.get("reason", ""))
        audit.log(request, "user_rejected", target_type="user", target_id=u.id, target_label=u.username, reason=request.data.get("reason", ""))
        return Response(user_row(User.objects.get(pk=u.pk)))


class AdminAdminViewSet(viewsets.ViewSet):
    """The administrators list. The main administrator (earliest superuser) can never be removed."""

    permission_classes = [IsPlatformAdmin]

    def list(self, request):
        main = access.main_admin()
        users = User.objects.filter(Q(is_superuser=True) | Q(platform_admin__isnull=False), is_active=True).distinct().order_by("id")
        return Response([{"id": u.id, "username": u.username, "email": u.email, "full_name": u.get_full_name(), "is_main": bool(main and u.pk == main.pk),
                          "removable": bool(not (main and u.pk == main.pk) and getattr(u, "platform_admin", None) is not None and u.pk != request.user.pk)}
                         for u in users])

    def create(self, request):
        d = request.data
        row, created = services.add_admin(request.user, user_ref=d.get("user", ""), username=d.get("username", ""), email=d.get("email", ""), full_name=d.get("full_name", ""))
        audit.log(request, "admin_added", target_type="user", target_id=row.user_id, target_label=row.user.username, new_account=created)
        out = {"id": row.user_id, "username": row.user.username}
        if created:
            out["setup"] = services.setup_link(request, row.user)
        return Response(out, status=201)

    def destroy(self, request, pk=None):
        u = _user(pk)
        services.remove_admin(request.user, u)
        audit.log(request, "admin_removed", target_type="user", target_id=u.id, target_label=u.username)
        return Response(status=204)


class OverviewView(viewsets.ViewSet):
    permission_classes = [IsPlatformAdmin]

    def list(self, request):
        orgs = dict(Organization.objects.values_list("approval_status").annotate(n=Count("id")))
        users = {"pending": AccountApproval.objects.filter(status="pending").count(), "rejected": AccountApproval.objects.filter(status="rejected").count()}
        awaiting = sum(1 for o in Organization.objects.filter(self_registered=True, approval_status="approved") if not _has_sub(o))
        return Response({"organizations": {"pending": orgs.get("pending", 0), "approved": orgs.get("approved", 0), "rejected": orgs.get("rejected", 0)},
                         "users": users, "admins": len(AdminAdminViewSet().list(request).data), "awaiting_activation": awaiting})


def _has_sub(o):
    from apps.subscriptions.models import Subscription

    return Subscription.objects.filter(organization=o).exists()


class AuditLogView(viewsets.ViewSet):
    permission_classes = [IsPlatformAdmin]

    def list(self, request):
        qs = AdminAuditLog.objects.all()
        a = request.query_params.get("action")
        if a:
            qs = qs.filter(action=a)
        return Response([{"id": e.id, "at": e.created_at, "actor": e.actor_name, "action": e.action, "target_type": e.target_type, "target_id": e.target_id,
                          "target": e.target_label, "detail": e.detail, "ip": e.ip_address} for e in qs[:300]])
