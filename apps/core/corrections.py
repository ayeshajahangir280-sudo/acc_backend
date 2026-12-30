"""Edit for documents.

Posted documents are never changed. "Correct and repost" voids the original through its normal void service (reversing
journal and stock) and creates the corrected one through its normal create service, in ONE transaction. Every existing
guard (period lock, branch access, reconciled bank lines, returns / allocations / credits / refunds, stock) therefore
applies unchanged, and any failure leaves the original exactly as it was.

Documents still waiting for approval have no journal, so they are edited in place.
"""
from django.db import transaction
from rest_framework.decorators import action
from rest_framework.response import Response

from . import audit
from .errors import DomainError
from .idempotency import find_existing
from .models import AuditEntry


class CorrectableMixin:
    """Adds POST {id}/correct/ and GET {id}/history/ to a document viewset.

    The viewset provides:
      detail_serializer(obj)           -> full serialized document (for the "what changed" list)
      correction_blocker(doc)          -> raise DomainError when this document cannot be corrected
      void_original(doc)               -> the normal void service
      perform_replacement(data, doc)   -> (new_doc, created) using the normal create service
      update_pending(doc, data)        -> in-place edit (only for documents with an approval workflow)
    """

    # Fields that identify what kind of document this is; a correction may not turn one kind into another.
    fixed_fields = ()

    def detail_serializer(self, obj):
        return self.get_serializer(obj).data

    def correction_blocker(self, doc):
        pass

    def void_original(self, doc):
        raise NotImplementedError

    def perform_replacement(self, data, original):
        raise NotImplementedError

    def update_pending(self, doc, data):
        raise DomainError("This document cannot be edited.", "not_editable")

    def _snapshot(self, obj):
        return audit.snapshot(self.detail_serializer(type(obj).objects.get(pk=obj.pk)))

    @action(detail=True, methods=["post"])
    def correct(self, request, pk=None):
        visible = self.get_object()  # organization + branch scoped
        data = {k: request.data[k] for k in request.data}
        reason = str(data.pop("reason", "") or "").strip()
        key = data.get("idempotency_key")
        model = type(visible)
        with transaction.atomic():
            doc = model.objects.select_for_update().get(pk=visible.pk)
            existing = find_existing(model, request.organization, key)
            if existing is not None:
                if AuditEntry.objects.filter(organization=request.organization, record_type=audit.type_of(doc),
                                             record_id=doc.pk, replacement_id=existing.pk).exists():
                    return Response(self._correction_response(doc, existing), status=200)  # the same request sent twice
                raise DomainError("This request key was already used. Reload and try again.", "key_reused")
            for field in self.fixed_fields:
                if field in data and str(data[field]) != str(getattr(doc, field)):
                    raise DomainError(f"The {field} of a document cannot be changed by editing it.", "fixed_field")
                data[field] = getattr(doc, field)
            before = self._snapshot(doc)
            if doc.status == "pending":
                new = self.update_pending(doc, data)
                audit.record(request.organization, request.user, new, audit.diff(before, self._snapshot(new)), reason=reason)
                return Response(self._correction_response(None, new))
            if doc.status != "posted":
                raise DomainError("Only posted or pending documents can be edited.", "not_editable")
            if not reason:
                raise DomainError("Say why you are correcting this document.", "reason_required")
            self.correction_blocker(doc)
            from apps.inventory.services import deferred_stock_check

            with deferred_stock_check():
                self.void_original(doc)
                new, created = self.perform_replacement(data, doc)
            if not created:
                raise DomainError("This request key was already used. Reload and try again.", "key_reused")
            if new.status != "posted":
                raise DomainError("The corrected version would need approval, which would leave the books without either version. "
                                  "Void this document and enter the new one so it can be approved.", "needs_approval")
            changes = audit.diff(before, self._snapshot(new))
            changes.pop("number", None)
            changes.pop("status", None)
            audit.record(request.organization, request.user, doc, changes, action=AuditEntry.Action.CORRECT,
                         replacement=new, reason=reason)
        return Response(self._correction_response(doc, new), status=201)

    @staticmethod
    def _correction_response(old, new):
        return {"id": new.pk, "number": new.number, "status": new.status,
                "replaced": {"id": old.pk, "number": old.number} if old is not None else None}

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        return Response(audit.serialize_many(request.organization, audit.history(request.organization, self.get_object())))


def block_if_converted(doc):
    """An invoice / bill raised from an order is tracked line by line on that order; correcting it would desynchronise it."""
    from apps.orders.models import PurchaseOrderInvoice, SalesOrderInvoice

    link = SalesOrderInvoice if doc._meta.app_label == "sales" else PurchaseOrderInvoice
    if link.objects.filter(invoice=doc).exists():
        raise DomainError("This document was created from an order, which tracks how much has been invoiced. It cannot be edited; "
                          "void it and raise it again.", "from_order")
