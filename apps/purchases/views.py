from rest_framework.decorators import action
from rest_framework.response import Response

from apps.core.corrections import CorrectableMixin, block_if_converted
from apps.core.views import OrgCreateReadViewSet
from apps.documents.views import DocumentPdfMixin
from apps.treasury.credit_views import CreditActionsMixin

from . import services
from .models import PurchaseInvoice
from .serializers import PurchaseInvoiceListSerializer, PurchaseInvoiceSerializer


class PurchaseInvoiceViewSet(CorrectableMixin, DocumentPdfMixin, CreditActionsMixin, OrgCreateReadViewSet):
    """Purchase register (list/filter) + create + void. Posted documents are never edited or deleted."""

    branch_scoped = True
    doc_side = "purchases"
    credit_direction = "payment"
    queryset = PurchaseInvoice.objects.select_related("party").order_by("-date", "-id")
    filterset_fields = {"date": ["gte", "lte"], "party": ["exact"], "kind": ["exact"], "status": ["exact"]}
    search_fields = ["number", "party__name", "narration"]
    ordering_fields = ["date", "number", "total"]

    def get_serializer_class(self):
        return PurchaseInvoiceListSerializer if self.action == "list" else PurchaseInvoiceSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        return qs.prefetch_related("items") if self.action != "list" else qs

    fixed_fields = ("kind",)

    def detail_serializer(self, obj):
        return PurchaseInvoiceSerializer(obj, context=self.get_serializer_context()).data

    def correction_blocker(self, doc):
        block_if_converted(doc)

    def void_original(self, doc):
        services.void_document(doc, self.request.user)

    def perform_replacement(self, data, original):
        return self._create(data)

    def update_pending(self, doc, data):
        ser = PurchaseInvoiceSerializer(data=data, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        return services.update_pending(doc, self.request.user, party=d["party"], date=d["date"], items=d["items"],
                                       branch=d.get("branch"), narration=d.get("narration", ""), due_date=d.get("due_date"))

    def create(self, request, *args, **kwargs):
        doc, created = self._create(request.data)
        return Response(PurchaseInvoiceSerializer(doc, context=self.get_serializer_context()).data, status=201 if created else 200)

    def _create(self, data):
        request = self.request
        ser = PurchaseInvoiceSerializer(data=data, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        doc, created = services.create_document(
            request.organization, request.user, kind=d.get("kind", PurchaseInvoice.Kind.INVOICE), party=d["party"],
            date=d["date"], items=d["items"], branch=d.get("branch"), narration=d.get("narration", ""),
            original=d.get("original"), due_date=d.get("due_date"), idempotency_key=d.get("idempotency_key"),
        )
        return doc, created

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        doc = services.approve_document(self.get_object(), request.user, request.membership)
        return Response(PurchaseInvoiceListSerializer(doc).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        doc = services.reject_document(self.get_object(), request.user, request.membership, request.data.get("reason"))
        return Response(PurchaseInvoiceListSerializer(doc).data)

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        doc = services.void_document(self.get_object(), request.user)
        return Response(PurchaseInvoiceListSerializer(doc).data)

