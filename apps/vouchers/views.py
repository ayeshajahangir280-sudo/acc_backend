from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from apps.core import perms
from apps.core.corrections import CorrectableMixin
from apps.core.views import OrgCreateReadViewSet

from . import services
from .models import Voucher
from .serializers import VoucherListSerializer, VoucherSerializer


class VoucherViewSet(CorrectableMixin, OrgCreateReadViewSet):
    """General / Journal / Contra vouchers. Filter registers with ?type=general|journal|contra."""

    branch_scoped = True
    queryset = Voucher.objects.order_by("-date", "-id")
    fixed_fields = ("type",)

    def detail_serializer(self, obj):
        return VoucherSerializer(obj, context=self.get_serializer_context()).data

    def _check_opening(self, vtype):
        if vtype == "opening" and not perms.has(self.request.membership, "ledger", perms.MANAGE):
            raise PermissionDenied("Only owners/admins can enter opening balances.")

    def void_original(self, doc):
        self._check_opening(doc.type)
        services.void_voucher(doc, self.request.user)

    def perform_replacement(self, data, original):
        return self._create(data)
    filterset_fields = {"date": ["gte", "lte"], "type": ["exact"], "status": ["exact"]}
    search_fields = ["number", "narration"]
    ordering_fields = ["date", "number", "total"]

    def get_serializer_class(self):
        return VoucherListSerializer if self.action == "list" else VoucherSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        return qs.prefetch_related("lines") if self.action != "list" else qs

    def create(self, request, *args, **kwargs):
        v, created = self._create(request.data)
        return Response(VoucherSerializer(v, context=self.get_serializer_context()).data, status=201 if created else 200)

    def _create(self, data):
        request = self.request
        ser = VoucherSerializer(data=data, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        self._check_opening(d["type"])
        v, created = services.create_voucher(
            request.organization, request.user, d["type"], date=d["date"], lines=d["lines"],
            narration=d.get("narration", ""), branch=d.get("branch"), idempotency_key=d.get("idempotency_key"),
        )
        return v, created

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        return Response(VoucherListSerializer(services.void_voucher(self.get_object(), request.user)).data)
