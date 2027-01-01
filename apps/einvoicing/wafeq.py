"""Wafeq e-invoicing ASP adapter (UAE). Docs: https://docs.wafeq.com/uae-einvoicing/

Wafeq builds the PINT-AE XML itself from JSON, so this adapter sends invoice DATA, not the XML stored on EInvoice.
Sandbox and Live share one address; the API key prefix (pk_test_ / pk_live_) selects the mode, so it is checked here.
Credentials used: api_key only. The taxpayer and grant IDs are looked up with GET /grants by the company's TIN."""
import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from apps.core.errors import DomainError

from . import providers

BASE_URL = "https://api.wafeq.com/ae/v1"
KEY_PREFIX = {"sandbox": "pk_test_", "production": "pk_live_"}
TEST_BUYER_TIN = "1999200000"  # Wafeq Sandbox test buyer: forwarded, then reported
EMIRATES = {"DXB": ("dubai", "دبي", "dxb"), "AUH": ("abu dhabi", "abudhabi", "أبوظبي", "auh"), "SHJ": ("sharjah", "الشارقة", "shj"),
            "AJM": ("ajman", "عجمان", "ajm"), "UAQ": ("umm al quwain", "umm al-quwain", "uaq"),
            "RAK": ("ras al khaimah", "ras al-khaimah", "rak"), "FUJ": ("fujairah", "الفجيرة", "fuj")}
RETRY_HTTP = {408, 429, 500, 502, 503, 504}


class Invalid(Exception):
    """Our own data cannot be sent as it is."""


def _http(method, url, headers, body=None):
    """Returns (status, parsed JSON). Network errors are raised: the caller treats them as transient."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        data = {}
    return status, data


def emirate_code(address):
    """The emirate named LAST in a free-text address ("Sharjah Road, Dubai" is Dubai), or None."""
    text = (address or "").lower()
    best = (-1, None)
    for code, names in EMIRATES.items():
        for name in names:
            for m in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text):
                best = max(best, (m.start(), code))
    return best[1]


def buyer(party):
    address = " ".join((party.address or "").split())
    code = emirate_code(address)
    if not code:
        raise Invalid(f"Add the emirate (for example Dubai) to the address of {party.name}. "
                      "Buyers outside the UAE are not supported yet.")
    out = {"name": party.name, "address": {"street": address[:200], "city": EMIRATES[code][0].title(), "country": "AE",
                                           "country_subentity": code}}
    number = re.sub(r"[\s-]", "", party.tax_number or "")
    if re.fullmatch(r"(0235:)?\d{10}", number):
        out["id"] = "0235:" + number[-10:]
    elif re.fullmatch(r"\d{15}", number):
        out["vat_number"] = number
    elif number:
        out["identifier"] = number
    else:
        raise Invalid(f"Add a TIN (10 digits), VAT TRN (15 digits) or other registration number for {party.name}.")
    return out


def line(item):
    rate = Decimal(item.tax_rate)
    if rate != 5:
        raise Invalid(f"Line '{item.description or 'Item'}' has {rate.normalize():f}% tax. Only 5% lines can be sent: the software does "
                      "not record whether other lines are zero-rated, exempt or out of scope.")
    expected = (Decimal(item.quantity) * Decimal(item.unit_price)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    if expected != Decimal(item.net):
        raise Invalid(f"Line '{item.description or 'Item'}': quantity x price ({expected}) differs from the net amount ({item.net}). "
                      "Discounted or tax-inclusive lines are not supported yet.")
    return {"description": (item.description or "Item")[:200], "quantity": float(item.quantity), "unit_price": float(item.unit_price),
            "tax_category": "S", "tax_percent": 5}


def payload(einvoice, doc, original=None):
    """JSON body for POST /invoices or /credit-notes. `original` is the e-invoice of the credited invoice, if it was sent."""
    if einvoice.currency != "AED":
        raise Invalid("Only AED documents can be sent for now (no exchange rate is stored).")
    body = {"issue_date": doc.date.isoformat(), "source_id": f"sales-{doc.pk}", "currency": "AED",
            "customer": buyer(doc.party), "line_items": [line(i) for i in doc.items.all()]}
    if doc.kind == "return":
        body["credit_note_number"] = doc.number
        body["credit_note_reason_code"] = "DL8.61.1.D"  # return of goods / services
        if original is not None and original.external_id:
            body.update(previous_invoice_source="ap", previous_document_id=original.external_id)
        else:
            body.update(previous_invoice_source="external", previous_invoice_number=doc.original.number,
                        previous_invoice_issue_date=doc.original.date.isoformat())
    else:
        body["invoice_number"] = doc.number
        body["due_date"] = (doc.due_date or doc.date).isoformat()  # required by Wafeq; no due date means due on issue
    return body


def _field_error(e):
    """"due_date: Field required", so the message says which field is wrong."""
    if not isinstance(e, dict):
        return str(e)
    where = ".".join(str(p) for p in e.get("loc") or [] if p != "body")
    message = str(e.get("msg", e))
    return f"{where}: {message}" if where else message


def _errors(data):
    """Human-readable reason from any of Wafeq's error shapes."""
    if not isinstance(data, dict):
        return ""
    found = data.get("validation_errors") or data.get("errors") or []
    parts = [str(e.get("message") or e.get("msg") or e) if isinstance(e, dict) else str(e) for e in found]
    for key in ("error", "detail", "message"):
        v = data.get(key)
        if v and not parts:
            if isinstance(v, list):
                parts = [_field_error(e) for e in v]
            else:
                parts = [str(v.get("message") or v.get("code") or v) if isinstance(v, dict) else str(v)]
    return "; ".join(parts)[:500]


class WafeqAdapter(providers.AspAdapter):
    code, label = "wafeq", "E-invoicing network (UAE)"

    # --- plumbing -----------------------------------------------------------------------------------------------
    def _headers(self, cfg, credentials):
        key = (credentials.get("api_key") or "").strip()
        if not key.startswith(KEY_PREFIX.get(cfg.environment, "?")):
            raise DomainError(f"The {cfg.get_environment_display()} environment needs an API key starting with "
                              f"{KEY_PREFIX.get(cfg.environment)}.", "wrong_key_mode")
        if (cfg.api_base_url or "").rstrip("/") != BASE_URL:
            raise DomainError(f"The API address must be {BASE_URL}.", "wrong_api_address")
        return {"Authorization": f"Api-Key {key}", "Accept": "application/json", "User-Agent": "accounting-software/1.0"}

    def _taxpayer_headers(self, cfg, credentials):
        headers = self._headers(cfg, credentials)
        status, grants = _http("GET", BASE_URL + "/grants", headers)
        if status != 200 or not isinstance(grants, list):
            raise DomainError(f"The e-invoicing service refused the API key (HTTP {status}). {_errors(grants)}", "wafeq_auth" if status in (401, 403) else "wafeq_unavailable")
        tin = re.sub(r"\D", "", cfg.peppol_participant_id or "")[-10:]
        match = [g for g in grants if not g.get("revoked_at") and str(g.get("tin")) == tin and "invoices:write" in (g.get("scopes") or [])]
        if not match:
            raise DomainError(f"No connected taxpayer has TIN {tin or '(empty)'} with permission to send invoices. Connect the "
                              "business with the e-invoicing service, then enter its 10-digit TIN as the Peppol participant ID.", "no_taxpayer")
        return {**headers, "x-ae-taxpayer-id": match[0]["taxpayer_id"], "x-ae-grant-id": match[0]["grant_id"]}

    # --- adapter interface --------------------------------------------------------------------------------------
    def test_connection(self, cfg, credentials):
        try:
            self._taxpayer_headers(cfg, credentials)
        except DomainError as exc:
            return providers.Result(False, exc.message, exc.code)
        return providers.Result(True, "Connected to the e-invoicing service and found this company's taxpayer.")

    def test_exchange(self, cfg, credentials):
        """Validate only: Wafeq runs every check but keeps, delivers and reports nothing. Safe in both modes."""
        try:
            headers = self._taxpayer_headers(cfg, credentials)
        except DomainError as exc:
            return providers.Result(False, exc.message, exc.code)
        if cfg.environment != "sandbox":
            return providers.Result(True, "Live connection checked. No test document was sent.")
        today = date.today().isoformat()
        body = {"invoice_number": "CONNECTION-TEST", "issue_date": today, "due_date": today, "currency": "AED",
                "customer": {"id": "0235:" + TEST_BUYER_TIN, "name": "Test Buyer LLC", "vat_number": TEST_BUYER_TIN + "00003",
                             "address": {"street": "1 Sheikh Zayed Road", "city": "Dubai", "country": "AE", "country_subentity": "DXB"}},
                "line_items": [{"description": "Connection test", "quantity": 1, "unit_price": 100, "tax_category": "S", "tax_percent": 5}]}
        status, data = _http("POST", BASE_URL + "/invoices/validate", {**headers, "Content-Type": "application/json"},
                             json.dumps(body).encode())
        if status == 200 and isinstance(data, dict) and data.get("valid"):
            return providers.Result(True, f"Sandbox check passed (route: {data.get('route', 'unknown')}). Nothing was sent.")
        return providers.Result(False, f"Sandbox check failed (HTTP {status}): {_errors(data)}", "validation_failed")

    def send(self, cfg, credentials, einvoice):
        from apps.einvoicing.models import EInvoice
        from apps.sales.models import SalesInvoice

        doc = SalesInvoice.objects.select_related("party", "original").prefetch_related("items").get(
            pk=einvoice.source_id, organization_id=einvoice.organization_id)
        original = None
        if doc.kind == "return":
            original = EInvoice.objects.filter(organization_id=einvoice.organization_id, source_type="sales_invoice",
                                               source_id=doc.original_id).first()
        try:
            raw = json.dumps(payload(einvoice, doc, original), sort_keys=True).encode()
        except Invalid as exc:
            return providers.Result(False, str(exc), "data_incomplete", asp_status="rejected")
        headers = self._taxpayer_headers(cfg, credentials)
        # Same document and same body give the same key, so a retry after a timeout can never send it twice.
        headers.update({"Content-Type": "application/json", "Prefer": "respond-async",
                        "Idempotency-Key": f"ei-{einvoice.organization_id}-{einvoice.pk}-{hashlib.sha256(raw).hexdigest()[:16]}"})
        path = "/credit-notes" if doc.kind == "return" else "/invoices"
        status, data = _http("POST", BASE_URL + path, headers, raw)
        return self.read_submission(status, data)

    @staticmethod
    def read_submission(status, data):
        data = data if isinstance(data, dict) else {}
        state, document_id = str(data.get("status") or ""), str(data.get("document_id") or "")
        if status in (200, 202) and document_id:
            delivery = {"delivered": "ok", "failed": "failed"}.get(state, "")
            return providers.Result(True, f"Accepted for delivery ({state}).", external_id=document_id, delivery_status=delivery,
                                    detail={"service_status": state})
        message = _errors(data) or f"The e-invoicing service answered HTTP {status}."
        if status in RETRY_HTTP or (status == 409 and "idempotency_in_progress" in json.dumps(data)):
            return providers.Result(False, message, f"http_{status}", retryable=True)
        if status in (200, 422):  # refused: nothing was kept, so it can be corrected and retried
            return providers.Result(False, message, state[:60] or "refused", asp_status="rejected")
        return providers.Result(False, message, f"http_{status}")

    def poll(self, cfg, credentials, einvoice):
        path = "/credit-notes/" if einvoice.kind == "credit_note" else "/invoices/"
        status, data = _http("GET", BASE_URL + path + urllib.parse.quote(einvoice.external_id, safe=""),
                             self._taxpayer_headers(cfg, credentials))
        return self.read_status(status, data)

    @staticmethod
    def read_status(status, data):
        if status != 200 or not isinstance(data, dict):
            return providers.Result(False, _errors(data) or f"The e-invoicing service answered HTTP {status}.", f"http_{status}", retryable=True)
        d, t = str(data.get("delivery_status") or ""), str(data.get("tdd_status") or "")
        delivery = {"forwarded": "ok", "delivered_confirmed": "ok", "rejected": "rejected", "failed": "failed",
                    "attention_required": "failed"}.get(d, "")
        message = f"Delivery {d or 'unknown'}, FTA report {t or 'unknown'}."
        if delivery == "rejected" or t in ("rejected", "withdrawn", "not_reported"):
            return providers.Result(False, f"{message} {data.get('delivery_reason_text') or ''}".strip(), t or d, delivery_status=delivery,
                                    fta_status="rejected" if t in ("rejected", "withdrawn", "not_reported") else "")
        # "reported" counts only once delivery has finished too: a late rejection withdraws the report, so keep polling.
        final = bool(delivery) or d == "not_applicable"
        return providers.Result(True, message, external_id=str(data.get("id") or ""), delivery_status=delivery,
                                fta_status="ok" if t == "reported" and final else "")


providers.REGISTRY[WafeqAdapter.code] = WafeqAdapter()
