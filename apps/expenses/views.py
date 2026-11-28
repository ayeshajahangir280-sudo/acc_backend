import os

from django.http import FileResponse, Http404
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.core.corrections import CorrectableMixin
from apps.core.errors import DomainError
from apps.core.views import OrgCreateReadViewSet

from . import services
from .models import Expense
from .serializers import ExpenseListSerializer, ExpenseReceiptSerializer, ExpenseSerializer


class ExpenseViewSet(CorrectableMixin, OrgCreateReadViewSet):
    """Expenses: create / list / retrieve / void, plus a receipt attachment. Filter with ?expense_account=&vendor=&branch=&status=."""

    branch_scoped = True
    queryset = Expense.objects.select_related("expense_account", "paid_through", "vendor").prefetch_related("attachments").order_by("-date", "-id")
    filterset_fields = {"date": ["gte", "lte"], "expense_account": ["exact"], "vendor": ["exact"], "branch": ["exact"], "status": ["exact"],
                       "is_billable": ["exact"], "customer": ["exact"]}
    search_fields = ["number", "reference", "narration"]
    ordering_fields = ["date", "number", "total"]
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def get_serializer_class(self):
        return ExpenseListSerializer if self.action == "list" else ExpenseSerializer

    def detail_serializer(self, obj):
        return ExpenseListSerializer(obj, context=self.get_serializer_context()).data

    def correction_blocker(self, doc):
        if doc.billed_invoice_id:
            raise DomainError("This expense has been billed to a customer; void that invoice first.", "expense_billed")

    def void_original(self, doc):
        services.void_expense(doc, self.request.user)

    def perform_replacement(self, data, original):
        new, created = self._create(data)
        if created:
            services.copy_receipts(original, new, self.request.user)
        return new, created

    def _validated(self, data):
        ser = ExpenseSerializer(data=data, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        return d, dict(
            date=d["date"], expense_account=d["expense_account"], paid_through=d["paid_through"], amount=d["amount"],
            tax_rate=d.get("tax_rate") or 0, amount_includes_tax=d.get("amount_includes_tax", False), vendor=d.get("vendor"),
            reference=d.get("reference", ""), narration=d.get("narration", ""), branch=d.get("branch"),
            is_billable=d.get("is_billable", False), customer=d.get("customer"))

    def update_pending(self, doc, data):
        _, kwargs = self._validated(data)
        return services.update_pending(doc, self.request.user, **kwargs)

    def _create(self, data):
        d, kwargs = self._validated(data)
        return services.create_expense(self.request.organization, self.request.user, idempotency_key=d.get("idempotency_key"), **kwargs)

    def create(self, request, *args, **kwargs):
        exp, created = self._create(request.data)
        return Response(ExpenseListSerializer(exp).data, status=201 if created else 200)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return Response(ExpenseListSerializer(services.approve_expense(self.get_object(), request.user, request.membership)).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return Response(ExpenseListSerializer(services.reject_expense(self.get_object(), request.user, request.membership, request.data.get("reason"))).data)

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        return Response(ExpenseListSerializer(services.void_expense(self.get_object(), request.user)).data)

    @action(detail=True, methods=["get", "post"], url_path="receipts")
    def receipts(self, request, pk=None):
        """Several receipts per expense (up to 5): GET lists, POST (multipart 'file') adds one."""
        exp = self.get_object()
        if request.method == "POST":
            upload = request.FILES.get("file")
            if upload is None:
                raise DomainError("Send the receipt as multipart field 'file'.", "receipt_missing")
            return Response(ExpenseReceiptSerializer(services.add_attachment(exp, upload, request.user)).data, status=201)
        return Response(ExpenseReceiptSerializer(exp.attachments.all().order_by("id"), many=True).data)

    @action(detail=True, methods=["get", "delete"], url_path=r"receipts/(?P<rid>\d+)")
    def receipt_file(self, request, pk=None, rid=None):
        exp = self.get_object()
        att = exp.attachments.filter(pk=rid).first()
        if att is None:
            raise Http404
        if request.method == "DELETE":
            services.remove_attachment(att)
            return Response(status=204)
        resp = FileResponse(att.file.open("rb"), as_attachment=True, filename=att.name, content_type=att.content_type)
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    @action(detail=True, methods=["post", "get"], url_path="receipt")
    def receipt(self, request, pk=None):
        exp = self.get_object()  # branch/org scoped: out-of-scope expenses are 404 here too
        if request.method == "POST":
            upload = request.FILES.get("file")
            if upload is None:
                raise DomainError("Send the receipt as multipart field 'file'.", "receipt_missing")
            return Response(ExpenseListSerializer(services.attach_receipt(exp, upload)).data)
        if not exp.receipt:
            raise Http404
        resp = FileResponse(exp.receipt.open("rb"), as_attachment=True, filename=os.path.basename(exp.receipt.name))
        resp["X-Content-Type-Options"] = "nosniff"
        return resp
