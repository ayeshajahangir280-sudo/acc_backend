from django.db import transaction
from django.db.models import Min, Sum
from rest_framework import serializers

from apps.core.models import next_number

from . import services
from .models import Item, Location, ProductionInput, ProductionOrder, StockMovement


def check_org(org, **objs):
    for name, obj in objs.items():
        if obj is not None and obj.organization_id != org.id:
            raise serializers.ValidationError({name: "Not found."})


class ItemSerializer(serializers.ModelSerializer):
    # Left empty, the item ID is generated: RM-000001 for raw materials, FG-000001 for finished goods.
    sku = serializers.CharField(max_length=40, required=False, allow_blank=True)
    # Opening stock is not a column on the item: it is recorded as an "opening" movement in the stock ledger.
    opening_quantity = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True, min_value=0, write_only=True)
    opening_date = serializers.DateField(required=False, allow_null=True, write_only=True)
    unit_cost = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True, min_value=0, write_only=True)

    class Meta:
        model = Item
        fields = ["id", "sku", "name", "kind", "unit", "is_active", "opening_quantity", "opening_date", "unit_cost"]
        validators = []

    def to_representation(self, obj):
        data = super().to_representation(obj)
        opening = obj.movements.filter(type=StockMovement.Type.OPENING).aggregate(q=Sum("quantity"), d=Min("date"))
        data["opening_quantity"] = None if opening["q"] is None else f"{opening['q']:.4f}"
        data["opening_date"] = None if opening["d"] is None else opening["d"].isoformat()
        return data

    def validate(self, a):
        if a.get("opening_quantity") and not a.get("opening_date"):
            raise serializers.ValidationError({"opening_date": "Enter the date the opening stock is as on."})
        return a

    def validate_sku(self, v):
        if not v:
            return v
        qs = Item.objects.filter(organization=self.context["organization"], sku=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("SKU already exists.")
        return v

    def validate_kind(self, v):
        if self.instance and self.instance.kind != v and self.instance.movements.exists():
            raise serializers.ValidationError("Kind cannot change once the item has stock movements.")
        return v

    def _next_sku(self, org, kind):
        key, prefix = (("inventory.raw_material", "RM") if kind == Item.Kind.RAW_MATERIAL else ("inventory.finished_good", "FG"))
        sku = next_number(org, key, prefix)
        while Item.objects.filter(organization=org, sku=sku).exists():  # someone typed this code by hand earlier
            sku = next_number(org, key, prefix)
        return sku

    def _record_opening(self, item, quantity, date, unit_cost):
        if not quantity:
            return
        if item.movements.filter(type=StockMovement.Type.OPENING).exists():
            raise serializers.ValidationError({"opening_quantity": "Opening stock is already recorded for this item."})
        org = self.context["organization"]
        services.adjust_stock(org, self.context["request"].user, item=item, location=services.default_location(org),
                              quantity=quantity, date=date, mtype=StockMovement.Type.OPENING, unit_cost=unit_cost)

    @transaction.atomic
    def create(self, data):
        org = self.context["organization"]
        opening = [data.pop(k, None) for k in ("opening_quantity", "opening_date", "unit_cost")]
        data["sku"] = data.get("sku") or self._next_sku(org, data["kind"])
        item = Item.objects.create(organization=org, **data)
        self._record_opening(item, *opening)
        return item

    @transaction.atomic
    def update(self, item, data):
        opening = [data.pop(k, None) for k in ("opening_quantity", "opening_date", "unit_cost")]
        if not data.get("sku"):
            data.pop("sku", None)
        item = super().update(item, data)
        self._record_opening(item, *opening)
        return item


class LocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = ["id", "name", "kind", "is_active"]
        read_only_fields = ["kind"]
        validators = []

    def validate_name(self, v):
        qs = Location.objects.filter(organization=self.context["organization"], name=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A location with this name already exists.")
        return v

    def create(self, data):
        return Location.objects.create(organization=self.context["organization"], kind=Location.Kind.WAREHOUSE, **data)


class MovementSerializer(serializers.ModelSerializer):
    sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    location_name = serializers.CharField(source="location.name", read_only=True)

    class Meta:
        model = StockMovement
        fields = ["id", "date", "sku", "item_name", "location_name", "quantity", "type", "ref_type", "ref_id", "note"]


class AdjustmentSerializer(serializers.Serializer):
    item = serializers.PrimaryKeyRelatedField(queryset=Item.objects.all())
    location = serializers.PrimaryKeyRelatedField(queryset=Location.objects.all(), required=False, allow_null=True)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=4)
    date = serializers.DateField()
    type = serializers.ChoiceField(choices=["opening", "adjustment"], default="adjustment")
    note = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    unit_cost = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True, min_value=0)

    def validate(self, a):
        check_org(self.context["organization"], item=a["item"], location=a.get("location"))
        return a


class ProductionInputSerializer(serializers.ModelSerializer):
    item = serializers.PrimaryKeyRelatedField(queryset=Item.objects.all())
    sku = serializers.CharField(source="item.sku", read_only=True)

    class Meta:
        model = ProductionInput
        fields = ["item", "sku", "quantity"]


class ProductionListSerializer(serializers.ModelSerializer):
    sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    location_name = serializers.CharField(source="location.name", read_only=True)

    class Meta:
        model = ProductionOrder
        fields = ["id", "number", "date", "item", "sku", "item_name", "quantity", "location", "location_name", "status", "note"]


class ProductionSerializer(ProductionListSerializer):
    inputs = ProductionInputSerializer(many=True)
    item = serializers.PrimaryKeyRelatedField(queryset=Item.objects.all())
    location = serializers.PrimaryKeyRelatedField(queryset=Location.objects.all(), required=False, allow_null=True)
    idempotency_key = serializers.CharField(max_length=64, required=False, allow_null=True, write_only=True)

    class Meta(ProductionListSerializer.Meta):
        fields = ProductionListSerializer.Meta.fields + ["inputs", "idempotency_key"]
        read_only_fields = ["number", "status"]

    def validate(self, a):
        org = self.context["organization"]
        check_org(org, item=a["item"], location=a.get("location"))
        for i in a["inputs"]:
            check_org(org, inputs=i["item"])
        return a
