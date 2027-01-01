from django.conf import settings
from django.http import HttpResponse
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core import audit, perms
from apps.core.errors import DomainError
from apps.core.views import OrgScopedMixin
from apps.organizations.access import scope_queryset
from apps.sales.models import SalesInvoice

from . import providers, services, xmlbuild
from .models import EInvoice, EInvoiceEvent, EInvoiceSettings

SETTINGS_FIELDS = ["provider", "environment", "api_base_url", "legal_name", "legal_entity_type", "trade_licence_no", "licence_authority",
                   "trn", "address_line", "city", "emirate", "peppol_scheme", "peppol_participant_id", "max_attempts"]


class SettingsSerializer(serializers.ModelSerializer):
    has_credentials = serializers.SerializerMethodField()

    class Meta:
        model = EInvoiceSettings
        fields = SETTINGS_FIELDS + ["country", "integration_status", "last_test_at", "last_test_ok", "last_test_message", "activated_at",
                                    "has_credentials"]
        read_only_fields = fields

    def get_has_credentials(self, obj):
        return bool(obj.credentials_enc)


class EInvoiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = EInvoice
        fields = ["id", "direction", "kind", "number", "issue_date", "counterparty", "currency", "amount", "tax_amount", "status",
                  "asp_status", "delivery_status", "fta_status", "error_code", "error_message", "attempts", "next_retry_at", "external_id",
                  "source_type", "source_id", "branch", "created_at"]
        read_only_fields = fields


class EventSerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.username", read_only=True, default=None)

    class Meta:
        model = EInvoiceEvent
        fields = ["id", "leg", "status", "message", "detail", "actor_name", "created_at"]
        read_only_fields = fields


def settings_state(org):
    cfg = services.get_settings(org)
    return {"settings": SettingsSerializer(cfg).data,
            "stages": [{"stage": s.stage, "title": services.STAGES[s.stage], "status": s.status, "note": s.note,
                        "completed_at": s.completed_at, "completed_by": s.completed_by.username if s.completed_by else None}
                       for s in services.stages(org)],
            "providers": providers.available(), "production_enabled": bool(getattr(settings, "EINVOICE_PRODUCTION_ENABLED", False)),
            "spec": {"verified": xmlbuild.SPEC_VERIFIED, "customization_id": xmlbuild.CUSTOMIZATION_ID, "profile_id": xmlbuild.PROFILE_ID}}


SETTINGS_ACTIONS = ("save", "stage", "run-tests", "activate", "deactivate")


def settings_action(org, user, op, data):
    """One onboarding action, shared by the organization's own endpoint and the platform administrator's."""
    if op == "save":
        creds = data.get("credentials") if isinstance(data.get("credentials"), dict) else None
        services.save_settings(org, user, {k: data[k] for k in SETTINGS_FIELDS if k in data}, creds)
    elif op == "stage":
        services.complete_stage(org, user, data.get("stage"), str(data.get("note", "")))
    else:
        {"run-tests": services.run_tests, "activate": services.activate, "deactivate": services.deactivate}[op](org, user)


class EInvoiceSettingsViewSet(OrgScopedMixin, viewsets.GenericViewSet):
    """Per-organization e-invoicing settings, tax profile and the seven onboarding stages."""

    queryset = EInvoiceSettings.objects.all()
    http_method_names = ["get", "post", "head", "options"]

    def _state(self, request):
        return settings_state(request.organization)

    def list(self, request):
        return Response(self._state(request))

    @action(detail=False, methods=["post"], url_path="save")
    def save(self, request):
        settings_action(request.organization, request.user, "save", request.data)
        return Response(self._state(request))

    @action(detail=False, methods=["post"], url_path="stage")
    def stage(self, request):
        settings_action(request.organization, request.user, "stage", request.data)
        return Response(self._state(request))

    @action(detail=False, methods=["post"], url_path="run-tests")
    def run_tests(self, request):
        settings_action(request.organization, request.user, "run-tests", request.data)
        return Response(self._state(request))

    @action(detail=False, methods=["post"], url_path="activate")
    def activate(self, request):
        settings_action(request.organization, request.user, "activate", request.data)
        return Response(self._state(request))

    @action(detail=False, methods=["post"], url_path="deactivate")
    def deactivate(self, request):
        settings_action(request.organization, request.user, "deactivate", request.data)
        return Response(self._state(request))


class EInvoiceViewSet(OrgScopedMixin, viewsets.ReadOnlyModelViewSet):
    queryset = EInvoice.objects.all()
    serializer_class = EInvoiceSerializer
    branch_scoped = True
    filterset_fields = {"status": ["exact"], "direction": ["exact"], "kind": ["exact"], "asp_status": ["exact"], "delivery_status": ["exact"],
                        "fta_status": ["exact"], "issue_date": ["gte", "lte"], "amount": ["gte", "lte"], "counterparty_party": ["exact"]}
    search_fields = ["number", "counterparty"]
    ordering_fields = ["created_at", "issue_date", "amount", "number"]

    @action(detail=False, methods=["get"])
    def summary(self, request):
        return Response({**services.summary(request.organization, self.filter_queryset(self.get_queryset())),
                         "integration_status": services.get_settings(request.organization).integration_status})

    @action(detail=False, methods=["post"])
    def queue(self, request):
        """Send a posted sales invoice / credit note through e-invoicing."""
        raw = str(request.data.get("sales_invoice", ""))
        qs = scope_queryset(SalesInvoice.objects.filter(organization=request.organization), request)
        doc = qs.filter(pk=raw).first() if raw.isdigit() else None
        if doc is None:
            raise DomainError("Sales invoice not found.", "invalid_invoice")
        if doc.kind == "return" and not perms.has(request.membership, "sales_returns", perms.VIEW):
            raise DomainError("Sales invoice not found.", "invalid_invoice")
        inv = services.queue_sales_document(request.organization, request.user, doc)
        return Response(self.get_serializer(inv).data, status=201)

    @action(detail=False, methods=["post"])
    def receive(self, request):
        """Record a received purchase invoice / credit note from its UBL XML."""
        inv = services.record_incoming(request.organization, request.user, str(request.data.get("xml", "")))
        return Response(self.get_serializer(inv).data, status=201)

    @action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        self.get_object()
        return Response(self.get_serializer(services.retry(pk, request.user)).data)

    @action(detail=True, methods=["post"])
    def refresh(self, request, pk=None):
        self.get_object()
        return Response(self.get_serializer(services.refresh(pk, request.user)).data)

    @action(detail=True, methods=["get"])
    def events(self, request, pk=None):
        return Response(EventSerializer(self.get_object().events.select_related("actor"), many=True).data)

    @action(detail=True, methods=["get"])
    def xml(self, request, pk=None):
        inv = self.get_object()
        response = HttpResponse(inv.xml, content_type="application/xml")
        response["Content-Disposition"] = f'attachment; filename="{inv.number}.xml"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
