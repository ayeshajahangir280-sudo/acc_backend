from rest_framework import serializers

from apps.ledger.models import Account
from apps.organizations.models import Branch
from apps.parties.models import Party

from .models import SalesInvoice, SalesItem


class SalesItemSerializer(serializers.ModelSerializer):
    description = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    # Ownership/eligibility is checked in the service (apps.ledger.income), which also applies the default when omitted.
    income_account = serializers.PrimaryKeyRelatedField(queryset=Account.objects.all(), required=False, allow_null=True)
    income_account_name = serializers.SerializerMethodField()

    class Meta:
        model = SalesItem
        fields = ["id", "description", "quantity", "unit_price", "tax_rate", "net", "tax", "gross", "item", "stock_value",
                  "income_account", "income_account_name"]
        read_only_fields = ["net", "tax", "gross", "stock_value"]

    def get_income_account_name(self, obj):
        # Lines posted before per-line accounts have no account stored: they were credited to Sales Revenue.
        if isinstance(obj, dict):
            return None
        return obj.income_account.name if obj.income_account_id else None


class SalesInvoiceListSerializer(serializers.ModelSerializer):
    party_name = serializers.CharField(source="party.name", read_only=True)

    class Meta:
        model = SalesInvoice
        fields = ["id", "number", "kind", "date", "party", "party_name", "original", "due_date", "subtotal", "tax_total", "total",
                  "status", "narration", "branch"]


class SalesInvoiceSerializer(SalesInvoiceListSerializer):
    items = SalesItemSerializer(many=True)
    party = serializers.PrimaryKeyRelatedField(queryset=Party.objects.all())
    original = serializers.PrimaryKeyRelatedField(queryset=SalesInvoice.objects.all(), required=False, allow_null=True)
    branch = serializers.PrimaryKeyRelatedField(queryset=Branch.objects.all(), required=False, allow_null=True)
    idempotency_key = serializers.CharField(max_length=64, required=False, allow_null=True, write_only=True)
    billable_expenses = serializers.ListField(child=serializers.IntegerField(), required=False, write_only=True)
    source_submission = serializers.SerializerMethodField()

    def get_source_submission(self, obj):
        """The sales submission this invoice was created from, and whether its document is available."""
        from apps.submissions.models import InvoiceSubmission

        sub = InvoiceSubmission.objects.filter(organization_id=obj.organization_id, sales_invoice=obj).first() if obj.pk else None
        return None if sub is None else {"id": sub.id, "invoice_number": sub.invoice_number, "file_name": sub.file_name, "has_file": bool(sub.file)}

    class Meta(SalesInvoiceListSerializer.Meta):
        fields = SalesInvoiceListSerializer.Meta.fields + ["items", "idempotency_key", "billable_expenses", "source_submission"]
        read_only_fields = ["number", "subtotal", "tax_total", "total", "status"]

    def validate(self, attrs):
        # Cross-tenant guard: related objects must belong to the caller's organization.
        org = self.context["organization"]
        for key in ("party", "original", "branch"):
            obj = attrs.get(key)
            if obj is not None and obj.organization_id != org.id:
                raise serializers.ValidationError({key: "Not found."})
        # A restricted user may not reference (e.g. return against) an invoice of a branch they cannot reach.
        original = attrs.get("original")
        request = self.context.get("request")
        if original is not None and request is not None:
            from apps.organizations.access import branch_visible

            if not branch_visible(request, original.branch_id):
                raise serializers.ValidationError({"original": "Not found."})
        return attrs
