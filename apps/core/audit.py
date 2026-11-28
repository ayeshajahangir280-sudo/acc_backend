"""Writing and reading the edit trail (apps.core.models.AuditEntry)."""
import json

from django.db.models import Q
from rest_framework.utils.encoders import JSONEncoder

from .models import AuditEntry

# Volatile or derived values that would only add noise to a "what changed" list.
IGNORED = {"id", "idempotency_key", "created_at", "updated_at"}
LINE_NOISE = {"id", "invoiced_qty", "remaining_qty", "stock_value", "income_account_name", "account_name", "sku", "item_name"}


def snapshot(data):
    """Plain JSON copy of serializer output, with per-line ids and derived values removed."""
    clean = json.loads(json.dumps(data, cls=JSONEncoder))
    out = {}
    for k, v in clean.items():
        if k in IGNORED:
            continue
        if isinstance(v, list):
            v = [{a: b for a, b in row.items() if a not in LINE_NOISE} if isinstance(row, dict) else row for row in v]
        out[k] = v
    return out


def diff(before, after):
    return {k: [before.get(k), after.get(k)] for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)}


def type_of(obj):
    return obj._meta.label_lower


def label_of(obj):
    return str(getattr(obj, "number", None) or getattr(obj, "name", None) or obj)[:200]


def record(org, user, obj, changes, *, action=AuditEntry.Action.EDIT, replacement=None, reason=""):
    if not changes and action == AuditEntry.Action.EDIT:
        return None
    return AuditEntry.objects.create(
        organization=org, user=user, action=action, record_type=type_of(obj), record_id=obj.pk, record_label=label_of(obj),
        replacement_id=getattr(replacement, "pk", None), replacement_label=label_of(replacement) if replacement is not None else "",
        reason=(reason or "")[:300], changes=changes)


def history(org, obj):
    """Entries for this record, following the correction chain in both directions."""
    rtype = type_of(obj)
    ids, frontier = {obj.pk}, [obj.pk]
    while frontier:
        rows = AuditEntry.objects.filter(organization=org, record_type=rtype, action=AuditEntry.Action.CORRECT).filter(
            Q(record_id__in=frontier) | Q(replacement_id__in=frontier)).values_list("record_id", "replacement_id")
        frontier = list({i for pair in rows for i in pair if i not in ids})
        ids.update(frontier)
    return AuditEntry.objects.filter(organization=org, record_type=rtype).filter(
        Q(record_id__in=ids) | Q(replacement_id__in=ids)).select_related("user").order_by("-id")


# Keys whose values are ledger account ids; "parent" and "category" mean an account only on these record types.
ACCOUNT_KEYS = {"account", "income_account", "expense_account", "paid_through", "cash_account", "counter_account",
                "default_income_account", "effective_income_account"}
TYPE_KEYS = {"ledger.account": {"parent"}, "banking.bankrule": {"category"}}


def _map_accounts(changes, rtype, fn):
    """Copy of `changes` with fn applied to every account id, including ids inside line lists."""
    keys = ACCOUNT_KEYS | TYPE_KEYS.get(rtype, set())

    def walk(key, value):
        if isinstance(value, list):
            return [walk(key, v) for v in value]
        if isinstance(value, dict):
            return {k: walk(k, v) for k, v in value.items()}
        return fn(value) if key in keys and type(value) is int else value

    return {k: walk(k, v) for k, v in changes.items()}


def serialize_many(org, entries):
    """API form of the entries. Account ids are shown as "code name"; the stored trail keeps the ids."""
    from apps.ledger.models import Account

    entries = list(entries)
    ids = set()
    for e in entries:
        _map_accounts(e.changes, e.record_type, lambda i: ids.add(i) or i)
    names = {pk: f"{code} {name}" for pk, code, name in
             Account.objects.filter(organization=org, pk__in=ids).values_list("pk", "code", "name")}
    return [{"id": e.id, "at": e.created_at, "by": e.user.get_username() if e.user else None, "action": e.action,
             "record_type": e.record_type, "record_id": e.record_id, "record": e.record_label,
             "replacement_id": e.replacement_id, "replacement": e.replacement_label, "reason": e.reason,
             "changes": _map_accounts(e.changes, e.record_type, lambda i: names.get(i, i))} for e in entries]
