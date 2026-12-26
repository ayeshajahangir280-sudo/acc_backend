from django.db.models import Count
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.errors import DomainError
from apps.core.permissions import IsOrgMember
from apps.organizations.models import Organization

from . import access, limits, services
from .models import FEATURES, Plan, Subscription, SubscriptionEvent


class IsPlatformAdmin(BasePermission):
    """The platform operator (a Django superuser), not an organization owner."""

    message = "Only the platform administrator can do this."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_superuser)


class PlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = Plan
        fields = ["id", "code", "name", "description", "currency", "monthly_price", "annual_price", "features", "max_invoices_per_month",
                  "max_users", "pricing_status", "is_active", "sort_order"]

    def validate_features(self, v):
        bad = [f for f in v if f not in FEATURES]
        if not isinstance(v, list) or bad:
            raise serializers.ValidationError(f"Unknown features: {', '.join(map(str, bad))}" if bad else "Features must be a list.")
        return sorted(set(v))

    def validate(self, attrs):
        for k in ("monthly_price", "annual_price"):
            if k in attrs and attrs[k] < 0:
                raise serializers.ValidationError({k: "Price cannot be negative."})
        return attrs


class PlanViewSet(viewsets.ModelViewSet):
    """Anyone signed in may read the plans (price list); only the platform administrator changes them. Never deleted."""

    queryset = Plan.objects.all()
    serializer_class = PlanSerializer
    pagination_class = None
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_permissions(self):
        return [IsAuthenticated()] if self.request.method in ("GET", "HEAD", "OPTIONS") else [IsPlatformAdmin()]

    def get_queryset(self):
        qs = super().get_queryset()
        return qs if self.request.user.is_superuser else qs.filter(is_active=True)

    @action(detail=False, methods=["get"])
    def features(self, request):
        return Response([{"key": k, "label": v} for k, v in FEATURES.items()])


def _sub_data(sub, with_usage=True):
    out = {"id": sub.id, "organization": sub.organization_id, "organization_name": sub.organization.name, "plan": sub.plan_id,
           "plan_name": sub.plan.name, "billing_period": sub.billing_period, "status": sub.status, "effective_status": access.effective_status(sub),
           "started_on": sub.started_on, "current_period_start": sub.current_period_start, "current_period_end": sub.current_period_end,
           "grace_days": sub.grace_days, "price": str(sub.price), "currency": sub.currency, "notes": sub.notes,
           "payment_provider": sub.payment_provider}
    if with_usage:
        out["usage"] = {"invoices_this_month": limits.invoices_this_month(sub.organization), "users": limits.used_seats(sub.organization, False)}
    return out


class EventSerializer(serializers.ModelSerializer):
    from_plan_name = serializers.CharField(source="from_plan.name", read_only=True, default=None)
    to_plan_name = serializers.CharField(source="to_plan.name", read_only=True, default=None)
    actor_name = serializers.CharField(source="actor.username", read_only=True, default=None)

    class Meta:
        model = SubscriptionEvent
        fields = ["id", "action", "from_plan_name", "to_plan_name", "detail", "note", "actor_name", "created_at"]


class SubscriptionAdminViewSet(viewsets.ViewSet):
    """Platform administrator: every organization's subscription. Organization owners cannot reach this."""

    permission_classes = [IsPlatformAdmin]

    def _org(self, pk):
        org = Organization.objects.filter(pk=pk).first() if str(pk).isdigit() else None
        if org is None:
            raise DomainError("Organization not found.", "org_not_found")
        return org

    def list(self, request):
        subs = Subscription.objects.select_related("organization", "plan").order_by("organization__name")
        status = request.query_params.get("status")
        rows = [_sub_data(s) for s in subs]
        if status:
            rows = [r for r in rows if r["effective_status"] == status]
        unsubscribed = Organization.objects.filter(is_active=True).exclude(pk__in=subs.values("organization_id")).order_by("name")
        return Response({"subscriptions": rows, "unrestricted": [{"id": o.id, "name": o.name} for o in unsubscribed]})

    @action(detail=False, methods=["get"])
    def summary(self, request):
        subs = list(Subscription.objects.select_related("plan"))
        by_status, by_plan = {}, {}
        for s in subs:
            by_status[access.effective_status(s)] = by_status.get(access.effective_status(s), 0) + 1
            by_plan[s.plan.name] = by_plan.get(s.plan.name, 0) + 1
        from django.utils import timezone

        soon = [s.organization.name for s in subs if 0 <= (s.current_period_end - timezone.localdate()).days <= 14]
        return Response({"total": len(subs), "by_status": by_status, "by_plan": by_plan, "expiring_within_14_days": soon,
                         "unrestricted_organizations": Organization.objects.filter(is_active=True).count() - len(subs)})

    def retrieve(self, request, pk=None):
        org = self._org(pk)
        sub = Subscription.objects.select_related("organization", "plan").filter(organization=org).first()
        return Response(_sub_data(sub) if sub else None)

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        d = request.data
        sub = services.assign(self._org(pk), request.user, plan=d.get("plan"), billing_period=d.get("billing_period", "monthly"),
                              grace_days=int(d.get("grace_days", 7)), notes=str(d.get("notes", "")))
        return Response(_sub_data(sub), status=201)

    @action(detail=True, methods=["post"], url_path="change-plan")
    def change_plan(self, request, pk=None):
        d = request.data
        sub = services.change_plan(self._org(pk), request.user, plan=d.get("plan"), billing_period=d.get("billing_period"), note=str(d.get("note", "")))
        return Response(_sub_data(sub))

    @action(detail=True, methods=["post"])
    def renew(self, request, pk=None):
        return Response(_sub_data(services.renew(self._org(pk), request.user, note=str(request.data.get("note", "")))))

    @action(detail=True, methods=["post"], url_path="set-status")
    def set_status(self, request, pk=None):
        return Response(_sub_data(services.set_status(self._org(pk), request.user, request.data.get("status"), str(request.data.get("note", "")))))

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        org = self._org(pk)
        return Response(EventSerializer(SubscriptionEvent.objects.filter(organization=org).select_related("from_plan", "to_plan", "actor"), many=True).data)


class MySubscriptionView(APIView):
    """The signed-in organization's own plan, status and usage (read-only). Organization-scoped through the permission table."""

    permission_classes = [IsOrgMember]

    def get(self, request):
        sub = access.current(request.organization)
        if sub is None:
            return Response({"subscribed": False, "message": "No plan is applied to this organization: all features are available."})
        data = _sub_data(sub)
        plan = sub.plan
        data.update({"subscribed": True, "features": [{"key": f, "label": FEATURES.get(f, f)} for f in plan.features],
                     "limits": {"invoices_per_month": plan.max_invoices_per_month, "users": plan.max_users}})
        if data["effective_status"] == "grace":
            data["warning"] = "Your subscription period has ended. Renew before the grace period ends to avoid read-only access."
        elif data["effective_status"] in ("expired", "suspended", "cancelled"):
            data["warning"] = f"Your subscription is {data['effective_status']}: the data is read-only until it is renewed."
        return Response(data)
