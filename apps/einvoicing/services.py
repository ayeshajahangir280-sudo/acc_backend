"""All e-invoicing state changes. Every transition writes an EInvoiceEvent; settings changes write an AuditEntry (never a secret)."""
import re
from datetime import timedelta

from django.conf import settings as dj_settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core import audit
from apps.core.errors import DomainError
from apps.organizations.access import scope_queryset  # noqa: F401  (used by views)
from apps.subscriptions import access

from . import crypto, providers, xmlbuild
from .models import EInvoice, EInvoiceEvent, EInvoiceSettings, OnboardingStage

E = EInvoice
STAGES = {1: "Company registration", 2: "Tax profile setup", 3: "ASP appointment (EmaraTax)", 4: "Peppol registration",
          5: "API activation", 6: "Testing and activation checks", 7: "Start e-invoicing"}
PROFILE_FIELDS = ["legal_name", "legal_entity_type", "trade_licence_no", "licence_authority", "trn", "address_line", "city", "emirate"]
KEY_FIELDS = ["provider", "environment", "api_base_url", "trn", "peppol_scheme", "peppol_participant_id"]


def get_settings(org):
    cfg, _ = EInvoiceSettings.objects.get_or_create(organization=org)
    for n in STAGES:
        OnboardingStage.objects.get_or_create(organization=org, stage=n)
    st = OnboardingStage.objects.get(organization=org, stage=1)
    if st.status != "done":  # having an account in the software is stage 1
        OnboardingStage.objects.filter(pk=st.pk).update(status="done", completed_at=timezone.now(), note="Organization account exists")
    return cfg


def stages(org):
    return list(OnboardingStage.objects.filter(organization=org).select_related("completed_by"))


def _event(inv, leg, status, message="", actor=None, **detail):
    return EInvoiceEvent.objects.create(organization_id=inv.organization_id, einvoice=inv, leg=leg, status=status, message=message[:500],
                                        detail=detail, actor=actor)


# --- settings and onboarding ----------------------------------------------------------------------------------------
PROFILE_LABELS = {"legal_name": "legal business name", "legal_entity_type": "legal entity type", "trade_licence_no": "trade licence number",
                  "licence_authority": "licensing authority", "trn": "TRN / TIN", "address_line": "registered address", "city": "city",
                  "emirate": "emirate"}


def clean_profile(data):
    """The company details needed to register a business for e-invoicing. All are required."""
    out = {f: str(data.get(f) or "").strip()[: EInvoiceSettings._meta.get_field(f).max_length] for f in PROFILE_FIELDS}
    out["trn"] = re.sub(r"\s+", "", str(data.get("trn") or ""))
    missing = [PROFILE_LABELS[f] for f in PROFILE_FIELDS if not out[f]]
    if missing:
        raise DomainError("Enter your " + ", ".join(missing) + ".", "profile_incomplete")
    if not re.fullmatch(r"\d{10,15}", out["trn"]):
        raise DomainError("The TRN/TIN must be 10 to 15 digits.", "invalid_trn")
    if EInvoiceSettings.objects.filter(trn=out["trn"]).exists():
        raise DomainError("This TRN / TIN is already registered.", "identifier_in_use")
    return out


def store_profile(org, user, profile):
    """Save the details given at registration and record the tax-profile stage as done."""
    save_settings(org, user, profile)
    _mark(org, user, 2, "Given at registration")


@transaction.atomic
def save_settings(org, user, data, credentials=None):
    cfg = EInvoiceSettings.objects.select_for_update().get(pk=get_settings(org).pk)
    before = {f: getattr(cfg, f) for f in PROFILE_FIELDS + KEY_FIELDS + ["max_attempts"]}
    for f in PROFILE_FIELDS + KEY_FIELDS + ["max_attempts"]:
        if f in data:
            setattr(cfg, f, data[f])
    cfg.trn = re.sub(r"\s+", "", cfg.trn or "")
    if cfg.trn and not re.fullmatch(r"\d{10,15}", cfg.trn):
        raise DomainError("The TRN/TIN must be 10 to 15 digits.", "invalid_trn")
    if cfg.provider and cfg.provider not in providers.REGISTRY:
        raise DomainError("This service provider is not supported by the software yet.", "provider_not_available")
    if not 1 <= cfg.max_attempts <= 20:
        raise DomainError("Attempts must be between 1 and 20.", "invalid_attempts")
    creds_changed = False
    if credentials:
        cfg.credentials_enc = crypto.encrypt({**crypto.decrypt(cfg.credentials_enc), **{k: v for k, v in credentials.items() if v}})
        creds_changed = True
    try:
        with transaction.atomic():
            cfg.save()
    except IntegrityError:
        raise DomainError("This TRN or Peppol participant ID is already registered to another legal entity. Each subscriber "
                          "needs its own.", "identifier_in_use")
    changes = audit.diff(before, {f: getattr(cfg, f) for f in before})
    if creds_changed:
        changes["credentials"] = ["(hidden)", "updated"]
    # Any change to the identity or connection of a tested / active integration sends it back to be tested again.
    if (creds_changed or any(f in changes for f in KEY_FIELDS)) and cfg.integration_status in ("tested", "active"):
        cfg.integration_status, cfg.activated_at, cfg.last_test_ok = "configured", None, None
        cfg.save(update_fields=["integration_status", "activated_at", "last_test_ok", "updated_at"])
        OnboardingStage.objects.filter(organization=org, stage__in=(6, 7)).update(status="pending", completed_at=None)
        changes["integration_status"] = ["tested/active", "configured"]
    audit.record(org, user, cfg, changes)
    return cfg


def _stage_done(org, n):
    return OnboardingStage.objects.filter(organization=org, stage=n, status="done").exists()


def _mark(org, user, n, note="", done=True):
    OnboardingStage.objects.filter(organization=org, stage=n).update(
        status="done" if done else "pending", note=note[:300], completed_at=timezone.now() if done else None, completed_by=user if done else None)


def complete_stage(org, user, n, note=""):
    cfg = get_settings(org)
    n = int(n)
    if n not in STAGES or n in (1, 6, 7):
        raise DomainError("This stage completes automatically (1), by running the tests (6) or by activation (7).", "invalid_stage")
    for prior in range(1, n):
        if not _stage_done(org, prior):
            raise DomainError(f"Complete stage {prior} ({STAGES[prior]}) first.", "stage_order")
    if n == 2:
        missing = [f.replace("_", " ") for f in PROFILE_FIELDS if not getattr(cfg, f)]
        if missing:
            raise DomainError("Complete the tax profile first: " + ", ".join(missing) + ".", "profile_incomplete")
    if n == 3 and not str(note).strip():
        raise DomainError("Note the appointment reference or date from EmaraTax.", "note_required")
    if n == 4 and not (cfg.peppol_scheme and cfg.peppol_participant_id):
        raise DomainError("Enter the Peppol participant ID your ASP registered for this company.", "peppol_missing")
    if n == 5:
        if not cfg.provider or not cfg.api_base_url or not cfg.credentials_enc:
            raise DomainError("Choose the provider, enter the API address and save the credentials first.", "connection_incomplete")
        providers.get_adapter(cfg.provider)
        cfg.integration_status = "configured"
        cfg.save(update_fields=["integration_status", "updated_at"])
    _mark(org, user, n, note)
    audit.record(org, user, cfg, {"onboarding_stage": [None, f"{n}: {STAGES[n]}"]})
    return cfg


def run_tests(org, user):
    """Stage 6: connection test and a sandbox exchange, through the real adapter. Both must succeed."""
    cfg = get_settings(org)
    if not _stage_done(org, 5):
        raise DomainError("Complete stage 5 (API activation) first.", "stage_order")
    adapter = providers.get_adapter(cfg.provider)
    creds = crypto.decrypt(cfg.credentials_enc)
    try:
        conn = adapter.test_connection(cfg, creds)
        exch = adapter.test_exchange(cfg, creds) if conn.ok else conn
    except Exception as exc:  # the provider is unreachable or misbehaving: a failed test, not a crash
        conn = exch = providers.Result(False, f"Could not reach the provider: {exc.__class__.__name__}", "adapter_error")
    ok = bool(conn.ok and exch.ok)
    cfg.last_test_at, cfg.last_test_ok = timezone.now(), ok
    cfg.last_test_message = (exch.message or conn.message)[:300]
    if ok:
        cfg.integration_status = "tested"
    cfg.save()
    _mark(org, user, 6, cfg.last_test_message, done=ok)
    audit.record(org, user, cfg, {"integration_test": [None, "passed" if ok else f"failed: {cfg.last_test_message}"]})
    return cfg


def activate(org, user):
    cfg = get_settings(org)
    for n in range(1, 7):
        if not _stage_done(org, n):
            raise DomainError(f"Complete stage {n} ({STAGES[n]}) first.", "stage_order")
    if cfg.integration_status not in ("tested", "active") or not cfg.last_test_ok:
        raise DomainError("Run the integration tests successfully before activating.", "not_tested")
    if cfg.environment == "production" and not getattr(dj_settings, "EINVOICE_PRODUCTION_ENABLED", False):
        raise DomainError("Production e-invoicing is switched off for this installation until the integration has been verified "
                          "against the official specification and certified. Use the sandbox environment.", "production_disabled")
    cfg.integration_status, cfg.activated_at, cfg.activated_by = "active", timezone.now(), user
    cfg.save()
    _mark(org, user, 7, f"Active in {cfg.environment}")
    audit.record(org, user, cfg, {"integration_status": ["tested", "active"]})
    return cfg


def deactivate(org, user):
    cfg = get_settings(org)
    if cfg.integration_status == "active":
        cfg.integration_status = "tested"
        cfg.save(update_fields=["integration_status", "updated_at"])
        _mark(org, user, 7, "", done=False)
        audit.record(org, user, cfg, {"integration_status": ["active", "tested"]})
    return cfg


# --- outgoing ------------------------------------------------------------------------------------------------------
def _require_active(org):
    cfg = get_settings(org)
    if cfg.integration_status != "active":
        raise DomainError("E-invoicing is not active for your business yet. It becomes available once your registration is complete.",
                          "einvoicing_not_active")
    return cfg


def _require_quota(org):
    """The e-invoicing package includes a number of documents (sent or received) per billing period."""
    sub = access.current(org)
    if sub is None or sub.einvoice_quota is None:
        return
    used = EInvoice.objects.filter(organization=org, created_at__date__gte=sub.current_period_start).count()
    if used >= sub.einvoice_quota:
        raise DomainError(f"You have used all {sub.einvoice_quota} e-invoice documents in this billing period.", "einvoice_quota_reached")


def queue_sales_document(org, user, doc):
    """Create the e-invoice for a POSTED sales invoice / return. Never creates a second one for the same document."""
    from apps.sales.models import SalesInvoice

    # Creating a NEW e-invoice is a write: an expired / suspended / cancelled subscription (or a plan without e-invoicing) refuses it.
    # Already-queued and already-sent e-invoices are different: transmit / refresh / process_due never look at the subscription,
    # so documents that were issued while the plan was valid still reach the ASP and still get their delivery / FTA status.
    access.assert_can_write(org, "einvoicing")
    cfg = _require_active(org)
    _require_quota(org)
    if doc.organization_id != org.id or doc.status != "posted":
        raise DomainError("Only a posted sales invoice or credit note can be sent.", "not_posted")
    existing = EInvoice.objects.filter(organization=org, source_type="sales_invoice", source_id=doc.pk).first()
    if existing:
        raise DomainError(f"{doc.number} has already been queued for e-invoicing (status: {existing.get_status_display()}).", "already_queued")
    doc = SalesInvoice.objects.select_related("party", "original", "branch").prefetch_related("items").get(pk=doc.pk)
    problems = xmlbuild.check_ready(cfg, doc, doc.party)
    if problems:
        raise DomainError(" ".join(problems), "not_ready")
    xml = xmlbuild.build(cfg, doc, doc.party, org.base_currency)
    try:
        with transaction.atomic():
            inv = EInvoice.objects.create(
                organization=org, direction=E.Direction.OUT, kind=E.Kind.CREDIT_NOTE if doc.kind == "return" else E.Kind.INVOICE,
                number=doc.number, issue_date=doc.date, counterparty=doc.party.name, counterparty_party=doc.party, branch=doc.branch,
                currency=org.base_currency, amount=doc.total, tax_amount=doc.tax_total, source_type="sales_invoice", source_id=doc.pk,
                xml=xml, xml_sha256=xmlbuild.digest(xml), created_by=user)
            _event(inv, "system", "queued", "Queued for transmission", user, spec_verified=xmlbuild.SPEC_VERIFIED)
    except IntegrityError:
        raise DomainError(f"{doc.number} has already been queued for e-invoicing.", "already_queued")
    transmit(inv.pk, user)
    return EInvoice.objects.get(pk=inv.pk)


def _backoff(attempts):
    return timedelta(seconds=min(60 * 2 ** max(attempts - 1, 0), 6 * 3600))


def transmit(pk, actor=None):
    """One transmission attempt. Idempotent: only a queued e-invoice is sent, and the row is locked while we decide."""
    with transaction.atomic():
        inv = EInvoice.objects.select_for_update().get(pk=pk)
        if inv.direction != E.Direction.OUT or inv.status != E.Status.QUEUED:
            return inv
        cfg = get_settings(inv.organization)
        inv.attempts += 1
        inv.status = E.Status.TRANSMITTING
        inv.save(update_fields=["attempts", "status", "updated_at"])
    try:
        res = providers.get_adapter(cfg.provider).send(cfg, crypto.decrypt(cfg.credentials_enc), inv)
    except DomainError as exc:
        res = providers.Result(False, exc.message if hasattr(exc, "message") else str(exc), "provider_not_available")
    except Exception as exc:  # network / provider failure: treated as transient
        res = providers.Result(False, f"Transmission error: {exc.__class__.__name__}", "adapter_error", retryable=True)
    with transaction.atomic():
        inv = EInvoice.objects.select_for_update().get(pk=pk)
        _apply(inv, res, cfg, actor)
    return inv


def _apply(inv, res, cfg, actor):
    inv.external_id = res.external_id or inv.external_id
    if res.ok:
        inv.asp_status = E.Leg.OK
        inv.delivery_status = _leg(res.delivery_status, inv.delivery_status)
        inv.fta_status = _leg(res.fta_status, inv.fta_status)
        inv.error_code = inv.error_message = ""
        inv.next_retry_at = None
        if inv.fta_status == E.Leg.OK:
            inv.status = E.Status.REPORTED
        else:  # accepted by the ASP; delivery / FTA reporting are confirmed later by polling
            inv.status = E.Status.DELIVERED if inv.delivery_status == E.Leg.OK else E.Status.SENT
            inv.next_retry_at = timezone.now() + timedelta(minutes=5)
    elif res.asp_status == "rejected" or res.delivery_status == "rejected" or res.fta_status == "rejected":
        inv.status = E.Status.REJECTED
        inv.asp_status = E.Leg.REJECTED if res.asp_status == "rejected" else _leg(res.asp_status, inv.asp_status)
        inv.delivery_status = _leg(res.delivery_status, inv.delivery_status)  # it can be delivered and still rejected by FTA
        inv.fta_status = E.Leg.REJECTED if res.fta_status == "rejected" else inv.fta_status
        inv.error_code, inv.error_message, inv.next_retry_at = res.code[:60], res.message[:500], None
    elif res.retryable and inv.attempts < cfg.max_attempts:
        inv.status, inv.next_retry_at = E.Status.QUEUED, timezone.now() + _backoff(inv.attempts)
        inv.error_code, inv.error_message = res.code[:60], res.message[:500]
    else:
        inv.status, inv.asp_status, inv.next_retry_at = E.Status.FAILED, E.Leg.FAILED, None
        inv.error_code, inv.error_message = res.code[:60], res.message[:500]
    inv.save()
    _event(inv, "asp", inv.status, res.message or inv.get_status_display(), actor, attempt=inv.attempts, code=res.code, **res.detail)


def _leg(value, current):
    return {"ok": E.Leg.OK, "rejected": E.Leg.REJECTED, "failed": E.Leg.FAILED}.get(value, current)


def refresh(pk, actor=None):
    """Ask the ASP for the delivery / FTA reporting status of something already accepted."""
    inv = EInvoice.objects.get(pk=pk)
    if inv.direction != E.Direction.OUT or inv.status not in (E.Status.SENT, E.Status.DELIVERED):
        return inv
    cfg = get_settings(inv.organization)
    try:
        res = providers.get_adapter(cfg.provider).poll(cfg, crypto.decrypt(cfg.credentials_enc), inv)
    except Exception as exc:
        res = providers.Result(False, f"Status check failed: {exc.__class__.__name__}", "adapter_error", retryable=True)
    with transaction.atomic():
        inv = EInvoice.objects.select_for_update().get(pk=pk)
        if res.ok:
            inv.delivery_status = _leg(res.delivery_status, inv.delivery_status)
            inv.fta_status = _leg(res.fta_status, inv.fta_status)
            inv.status = E.Status.REPORTED if inv.fta_status == E.Leg.OK else E.Status.DELIVERED if inv.delivery_status == E.Leg.OK else E.Status.SENT
            inv.next_retry_at = None if inv.status == E.Status.REPORTED else timezone.now() + timedelta(minutes=15)
            inv.save()
            _event(inv, "fta" if inv.fta_status == E.Leg.OK else "delivery", inv.status, res.message or "Status updated", actor, **res.detail)
        elif "rejected" in (res.delivery_status, res.fta_status):
            _apply(inv, res, cfg, actor)
        else:  # the status CHECK failed: the document is already with the ASP, so never re-send it or mark it failed
            inv.next_retry_at = timezone.now() + timedelta(minutes=15)
            inv.save(update_fields=["next_retry_at", "updated_at"])
            _event(inv, "asp", inv.status, res.message, actor, code=res.code)
    return inv


def retry(inv_pk, user):
    """Manual retry. A rejected invoice is rebuilt from its source document first (error correction)."""
    with transaction.atomic():
        inv = EInvoice.objects.select_for_update().get(pk=inv_pk)
        if inv.direction != E.Direction.OUT or inv.status not in (E.Status.FAILED, E.Status.REJECTED):
            raise DomainError("Only a failed or rejected outgoing e-invoice can be retried.", "not_retryable")
        _require_active(inv.organization)
        if inv.status == E.Status.REJECTED and inv.source_type == "sales_invoice":
            from apps.sales.models import SalesInvoice

            doc = SalesInvoice.objects.select_related("party", "original").prefetch_related("items").get(pk=inv.source_id)
            cfg = get_settings(inv.organization)
            problems = xmlbuild.check_ready(cfg, doc, doc.party)
            if problems:
                raise DomainError("Fix this first: " + " ".join(problems), "not_ready")
            inv.xml = xmlbuild.build(cfg, doc, doc.party, inv.currency)
            inv.xml_sha256 = xmlbuild.digest(inv.xml)
        inv.status, inv.attempts, inv.next_retry_at = E.Status.QUEUED, 0, None
        inv.asp_status = inv.delivery_status = inv.fta_status = E.Leg.PENDING
        inv.save()
        _event(inv, "system", "queued", "Retried by a user", user)
    return transmit(inv.pk, user)


def process_due(now=None):
    """Deliberately NOT subscription-gated (see queue_sales_document): it only continues e-invoices that already exist.
    For a scheduler (management command): send due retries, poll accepted invoices. Returns (sent, polled)."""
    now = now or timezone.now()
    sent = polled = 0
    for pk in EInvoice.objects.filter(status=E.Status.QUEUED, next_retry_at__lte=now).values_list("pk", flat=True):
        transmit(pk)
        sent += 1
    for pk in EInvoice.objects.filter(status__in=(E.Status.SENT, E.Status.DELIVERED), next_retry_at__lte=now).values_list("pk", flat=True):
        refresh(pk)
        polled += 1
    return sent, polled


# --- incoming --------------------------------------------------------------------------------------------------------
def record_incoming(org, user, xml_text):
    """Record a received purchase invoice / credit note. Duplicates (same supplier and number) are refused."""
    from apps.parties.models import Party

    get_settings(org)
    data = xmlbuild.parse_incoming(xml_text)
    party = Party.objects.filter(organization=org, name__iexact=data["supplier"], kind__in=["supplier", "both"]).first()
    try:
        with transaction.atomic():
            inv = EInvoice.objects.create(
                organization=org, direction=E.Direction.IN, kind=E.Kind.CREDIT_NOTE if data["kind"] == "credit_note" else E.Kind.INVOICE,
                number=data["number"], issue_date=data["issue_date"], counterparty=data["supplier"], counterparty_party=party,
                currency=data["currency"], amount=data["amount"], tax_amount=data["tax"], xml=xml_text, xml_sha256=xmlbuild.digest(xml_text),
                status=E.Status.RECEIVED, asp_status=E.Leg.OK, delivery_status=E.Leg.OK, fta_status=E.Leg.NA, created_by=user)
            _event(inv, "delivery", "received", "Received and recorded", user, matched_supplier=bool(party))
    except IntegrityError:
        raise DomainError(f"Invoice {data['number']} from {data['supplier']} has already been recorded.", "duplicate_invoice")
    return inv


def summary(org, qs):
    from django.db.models import Count, Sum

    counts = dict(qs.values_list("status").annotate(n=Count("id")).order_by())
    out = qs.filter(direction=E.Direction.OUT)
    return {"total": sum(counts.values()), "reported": counts.get("reported", 0),
            "pending": sum(counts.get(k, 0) for k in ("queued", "transmitting", "sent", "delivered")),
            "rejected": counts.get("rejected", 0), "failed": counts.get("failed", 0), "received": counts.get("received", 0),
            "outgoing": out.count(), "incoming": qs.filter(direction=E.Direction.IN).count(),
            "outgoing_amount": str(out.aggregate(s=Sum("amount"))["s"] or 0)}
