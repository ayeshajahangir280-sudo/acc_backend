from django.db.models import Count, Q
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.core import audit, perms
from apps.core.errors import DomainError, Forbidden
from apps.core.views import OrgScopedMixin
from apps.organizations.access import request_scope
from apps.organizations.models import Branch, Membership
from apps.sales.models import SalesInvoice

from . import services
from apps.parties.models import Party

from . import allocation
from .models import InvoiceNumberRange, InvoiceNumberUse, InvoiceSubmission, Notification


def is_reviewer(request):
    return perms.has(request.membership, "sales_submissions", perms.VIEW)


def serve_file(sub):
    """The stored document, streamed with hardened headers. Callers have already checked who may see this submission."""
    try:
        handle = sub.file.open("rb")
    except (FileNotFoundError, OSError, ValueError):
        raise Http404("The file is no longer available.")
    ext = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}.get(sub.content_type, "bin")
    response = FileResponse(handle, content_type=sub.content_type, filename=f"submission-{sub.pk}.{ext}")
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["Cache-Control"] = "private, no-store"
    return response


class SubmissionSerializer(serializers.ModelSerializer):
    submitted_by_name = serializers.CharField(source="submitted_by.username", read_only=True, default=None)
    submitted_at = serializers.DateTimeField(source="created_at", read_only=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True, default=None)

    class Meta:
        model = InvoiceSubmission
        # The stored file is deliberately not exposed: it is only reachable through the checked /file/ endpoint.
        fields = ["id", "invoice_number", "notes", "file_name", "content_type", "size", "status", "feedback", "branch",
                  "customer", "customer_name", "amount", "submitted_by", "submitted_by_name", "submitted_at"]
        read_only_fields = fields


class ReviewerSubmissionSerializer(SubmissionSerializer):
    reviewed_by_name = serializers.CharField(source="reviewed_by.username", read_only=True, default=None)
    processed_by_name = serializers.CharField(source="processed_by.username", read_only=True, default=None)
    sales_invoice_number = serializers.CharField(source="sales_invoice.number", read_only=True, default=None)
    sales_invoice_status = serializers.CharField(source="sales_invoice.status", read_only=True, default=None)

    class Meta(SubmissionSerializer.Meta):
        fields = SubmissionSerializer.Meta.fields + ["internal_notes", "reviewed_by_name", "reviewed_at", "processed_by_name",
                                                     "processed_at", "sales_invoice", "sales_invoice_number", "sales_invoice_status"]
        read_only_fields = fields


class SubmissionViewSet(OrgScopedMixin, mixins.CreateModelMixin, viewsets.ReadOnlyModelViewSet):
    """Submissions. Without "Sales submissions: view" a person sees only what they submitted. Never edited or deleted by
    the submitter; accounting changes go through {id}/review/."""

    queryset = InvoiceSubmission.objects.select_related("submitted_by", "reviewed_by", "processed_by", "sales_invoice")
    http_method_names = ["get", "post", "head", "options"]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filterset_fields = {"status": ["exact"], "submitted_by": ["exact"], "customer": ["exact"], "created_at": ["date__gte", "date__lte"]}
    search_fields = ["invoice_number", "customer__name"]
    ordering_fields = ["created_at", "invoice_number", "status"]

    def get_serializer_class(self):
        return ReviewerSubmissionSerializer if is_reviewer(self.request) else SubmissionSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        mine = Q(submitted_by=self.request.user)
        # ?mine=1 keeps the portal to one's own submissions even for someone with team view.
        if not is_reviewer(self.request) or self.request.query_params.get("mine"):
            return qs.filter(mine)
        scope = services.review_scope(self.request.membership)
        return qs if scope is None else qs.filter(mine | Q(branch_id__in=scope))

    def _branch(self):
        """The submitter's branch: theirs if they have exactly one, their choice if several, none if unassigned."""
        raw = self.request.data.get("branch")
        scope = request_scope(self.request)
        branches = Branch.objects.filter(organization=self.request.organization, is_active=True)
        if scope is not None:
            branches = branches.filter(pk__in=scope)
        if raw not in (None, ""):
            branch = branches.filter(pk=raw).first() if str(raw).isdigit() else None
            if branch is None:
                raise DomainError("You do not have access to this branch.", "branch_forbidden")
            return branch
        if scope is not None and scope:
            if len(branches) != 1:
                raise DomainError("Choose the branch this invoice belongs to.", "branch_required")
            return branches[0]
        return None

    def create(self, request, *args, **kwargs):
        sub = services.submit(request.organization, request.user, invoice_number=request.data.get("invoice_number"),
                              upload=request.FILES.get("file"), notes=request.data.get("notes", ""), branch=self._branch(),
                              customer_id=request.data.get("customer"), amount=request.data.get("amount"),
                              resubmit=request.data.get("resubmit"))
        return Response(self.get_serializer(sub).data, status=201)

    @action(detail=False, methods=["get"])
    def portal(self, request):
        """What the salesperson's portal shows: the number to use next, the ranges, and the counts. Reserves nothing."""
        org, user = request.organization, request.user
        ranges = InvoiceNumberRange.objects.filter(organization=org, salesperson=user)
        rows = [{"id": r.id, "start": r.start_no, "end": r.end_no, **allocation.stats(r)} for r in ranges]
        _, nxt = allocation.peek_next(org, user)
        counts = dict(InvoiceSubmission.objects.filter(organization=org, submitted_by=user).values_list("status").annotate(n=Count("id")).order_by())
        uses = InvoiceNumberUse.objects.filter(organization=org, used_by=user)
        return Response({
            "managed": bool(rows), "currency": org.base_currency, "next_number": nxt, "ranges": rows,
            "allocated": sum(r["total"] for r in rows), "used": uses.filter(kind="submitted").count(),
            "cancelled_numbers": uses.filter(kind="cancelled").count(), "remaining": sum(r["remaining"] for r in rows),
            "resubmittable": allocation.resubmittable(org, user),
            "submissions": {"total": sum(counts.values()), **{s: counts.get(s, 0) for s in InvoiceSubmission.Status.values}}})

    @action(detail=False, methods=["post"], url_path="cancel-number")
    def cancel_number(self, request):
        use = allocation.cancel_next(request.organization, request.user, request.data.get("reason"))
        return Response({"number": use.number, "reason": use.reason, "cancelled_at": use.created_at}, status=201)

    @action(detail=False, methods=["get"])
    def customers(self, request):
        """Customers for the submission form: id and name only, active ones of this organization (nothing financial)."""
        qs = Party.objects.filter(organization=request.organization, is_active=True, kind__in=["customer", "both"]).order_by("name")
        q = request.query_params.get("search", "").strip()
        if q:
            qs = qs.filter(name__icontains=q)
        return Response([{"id": c.id, "name": c.name} for c in qs[:30]])

    @action(detail=True, methods=["get"])
    def file(self, request, pk=None):
        return serve_file(self.get_object())

    @action(detail=True, methods=["post"])
    def process(self, request, pk=None):
        """Create and post the sales invoice for this submission, link it, mark it processed (one transaction)."""
        self.get_object()
        sub = services.process(request.organization, request.user, request.membership, pk)
        return Response(self.get_serializer(self.get_queryset().get(pk=sub.pk)).data)

    @action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        """Change status, feedback, internal notes or the linked sales invoice."""
        sub = self.get_object()
        if not is_reviewer(request):
            raise Forbidden("Reviewing needs access to Sales submissions.", "forbidden")
        data = request.data
        invoice = None
        set_invoice = "sales_invoice" in data
        if set_invoice and data.get("sales_invoice") not in (None, ""):
            if not perms.has(request.membership, "sales_invoices", perms.VIEW):
                raise Forbidden("Linking needs permission to view sales invoices.", "forbidden")
            raw = str(data.get("sales_invoice"))
            invoice = self._invoices().filter(pk=raw).first() if raw.isdigit() else None
            if invoice is None:
                raise DomainError("Sales invoice not found.", "invalid_invoice")
        sub = services.review(sub, request.user, status=data.get("status") or None, feedback=data.get("feedback"),
                              internal_notes=data.get("internal_notes"), sales_invoice=invoice, set_invoice=set_invoice)
        return Response(self.get_serializer(self.get_queryset().get(pk=sub.pk)).data)

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        return Response(audit.serialize_many(request.organization, audit.history(request.organization, self.get_object())))

    @action(detail=False, methods=["get"])
    def summary(self, request):
        counts = dict(self.get_queryset().values_list("status").annotate(n=Count("id")).order_by())
        out = {s: counts.get(s, 0) for s in InvoiceSubmission.Status.values}
        return Response({"total": sum(out.values()), **out})

    @action(detail=False, methods=["get"], url_path="my-branches")
    def my_branches(self, request):
        """The branches the caller is assigned to (empty for unrestricted roles and unassigned people: nothing to choose)."""
        scope = request_scope(request)
        qs = Branch.objects.filter(organization=request.organization, is_active=True, pk__in=scope or []).order_by("name")
        return Response([{"id": b.id, "name": b.name} for b in qs])

    def _invoices(self):
        qs = SalesInvoice.objects.filter(organization=self.request.organization, kind="invoice", status="posted")
        scope = request_scope(self.request)
        return qs if scope is None else qs.filter(branch_id__in=scope)

    @action(detail=False, methods=["get"], url_path="reviewer-options")
    def reviewer_options(self, request):
        """Salesperson filter values, and posted invoices to link (only for people who may view sales invoices)."""
        people = self.get_queryset().exclude(submitted_by=None).values_list("submitted_by", "submitted_by__username").distinct().order_by(
            "submitted_by__username")
        customers = self.get_queryset().exclude(customer=None).values_list("customer", "customer__name").distinct().order_by("customer__name")
        invoices = []
        if perms.has(request.membership, "sales_invoices", perms.VIEW):
            q = request.query_params.get("q", "").strip()
            qs = self._invoices().select_related("party")
            if q:
                qs = qs.filter(Q(number__icontains=q) | Q(party__name__icontains=q))
            invoices = [{"id": i.id, "number": i.number, "party": i.party.name, "date": i.date, "total": str(i.total)}
                        for i in qs.order_by("-date", "-id")[:20]]
        return Response({"salespeople": [{"id": i, "name": n} for i, n in people], "customers": [{"id": i, "name": n} for i, n in customers], "invoices": invoices})


class NotificationViewSet(OrgScopedMixin, viewsets.GenericViewSet):
    """The signed-in person's own submission notifications."""

    queryset = Notification.objects.all()

    def get_queryset(self):
        return super().get_queryset().filter(user=self.request.user)

    def list(self, request):
        qs = self.get_queryset()
        return Response({"unread": qs.filter(read_at=None).count(),
                         "results": [{"id": n.id, "message": n.message, "submission": n.submission_id, "at": n.created_at,
                                      "read": n.read_at is not None} for n in qs[:15]]})

    @action(detail=False, methods=["post"], url_path="mark-read")
    def mark_read(self, request):
        self.get_queryset().filter(read_at=None).update(read_at=timezone.now())
        return Response({"unread": 0})


class RangeSerializer(serializers.ModelSerializer):
    salesperson_name = serializers.SerializerMethodField()
    stats = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceNumberRange
        fields = ["id", "salesperson", "salesperson_name", "start_no", "end_no", "next_no", "stats"]
        read_only_fields = fields

    def get_salesperson_name(self, obj):
        return obj.salesperson.get_full_name() or obj.salesperson.get_username()

    def get_stats(self, obj):
        return allocation.stats(obj)


class InvoiceNumberRangeViewSet(OrgScopedMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin, viewsets.ReadOnlyModelViewSet):
    """Admin: hand invoice number ranges to salespeople. Never deleted (the numbers in them are history)."""

    queryset = InvoiceNumberRange.objects.select_related("salesperson")
    serializer_class = RangeSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]
    pagination_class = None
    filterset_fields = ["salesperson"]

    @staticmethod
    def _int(data, key):
        raw = data.get(key)
        if raw in (None, ""):
            return None
        try:
            return int(str(raw))
        except ValueError:
            raise DomainError("Numbers must be whole numbers.", "invalid_range")

    def create(self, request, *args, **kwargs):
        d = request.data
        rng = allocation.create_range(request.organization, request.user, salesperson_id=self._int(d, "salesperson"),
                                      start=self._int(d, "start_no"), end=self._int(d, "end_no"))
        return Response(self.get_serializer(rng).data, status=201)

    def partial_update(self, request, *args, **kwargs):
        d = request.data
        rng = allocation.update_range(request.organization, request.user, self.get_object(), start=self._int(d, "start_no"), end=self._int(d, "end_no"))
        return Response(self.get_serializer(rng).data)

    @action(detail=True, methods=["get"])
    def numbers(self, request, pk=None):
        """Every number that has left this range, with what happened to it. Unused numbers follow `next_no`."""
        rng = self.get_object()
        rows = rng.uses.select_related("submission__customer", "used_by").order_by("number")
        return Response([{"number": u.number, "kind": u.kind, "reason": u.reason, "used_by": u.used_by.get_username() if u.used_by else None,
                          "at": u.created_at, "submission": u.submission_id,
                          "status": u.submission.status if u.submission_id else None,
                          "customer": u.submission.customer.name if u.submission_id and u.submission.customer_id else None,
                          "amount": str(u.submission.amount) if u.submission_id and u.submission.amount is not None else None}
                         for u in rows])
