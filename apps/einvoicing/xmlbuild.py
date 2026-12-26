"""UBL 2.1 invoice / credit note generation for PINT-AE.

VERIFICATION STATUS: the UBL 2.1 element names below are the published OASIS standard. The PINT-AE specific values
(CUSTOMIZATION_ID, PROFILE_ID, the participant scheme, and any extra mandatory UAE fields) come from secondary sources
only and have NOT been checked against the official OpenPeppol PINT-AE artefacts. SPEC_VERIFIED stays False until someone
has compared this output with the official specification and schematron rules; the accredited ASP's validation remains the
authority. Nothing here claims FTA compliance."""
import hashlib
import re
from xml.etree import ElementTree as ET

from apps.core.errors import DomainError

SPEC_VERIFIED = False
CUSTOMIZATION_ID = "urn:peppol:pint:billing-1@ae-1"  # unverified
PROFILE_ID = "urn:peppol:bis:billing"  # unverified
NS = {
    "": "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}
CAC, CBC = "{%s}" % NS["cac"], "{%s}" % NS["cbc"]
MAX_INCOMING_BYTES = 2 * 1024 * 1024


def _el(parent, tag, text=None, **attrs):
    e = ET.SubElement(parent, tag)
    if text is not None:
        e.text = str(text)
    for k, v in attrs.items():
        e.set(k, str(v))
    return e


def _party(parent, wrapper, name, trn="", address="", city="", country="AE", endpoint=None, scheme=""):
    p = _el(_el(parent, CAC + wrapper), CAC + "Party")
    if endpoint:
        _el(p, CBC + "EndpointID", endpoint, schemeID=scheme)
    _el(_el(p, CAC + "PartyName"), CBC + "Name", name)
    a = _el(p, CAC + "PostalAddress")
    _el(a, CBC + "StreetName", address)
    _el(a, CBC + "CityName", city)
    _el(_el(a, CAC + "Country"), CBC + "IdentificationCode", country)
    if trn:
        pts = _el(p, CAC + "PartyTaxScheme")
        _el(pts, CBC + "CompanyID", trn)
        _el(_el(pts, CAC + "TaxScheme"), CBC + "ID", "VAT")
    _el(_el(p, CAC + "PartyLegalEntity"), CBC + "RegistrationName", name)
    return p


def check_ready(cfg, doc, party):
    """Required data this software must hold before it can produce the document. Returns a list of problems.

    This is a pre-check of OUR data, not schema or schematron validation (that is the ASP's job)."""
    problems = []
    for value, label in ((cfg.legal_name, "legal name"), (cfg.trn, "TRN/TIN"), (cfg.address_line, "registered address"),
                         (cfg.peppol_participant_id, "Peppol participant ID")):
        if not value:
            problems.append(f"Your {label} is missing in the e-invoicing tax profile.")
    if party is None or not party.name:
        problems.append("The customer has no name.")
    if not list(doc.items.all()):
        problems.append("The invoice has no lines.")
    if doc.kind == "return" and doc.original_id is None:
        problems.append("A credit note must reference the original invoice.")
    return problems


def build(cfg, doc, party, currency):
    """UBL Invoice (or CreditNote) for a posted sales invoice / sales return. Returns the XML text."""
    credit = doc.kind == "return"
    root_name = "CreditNote" if credit else "Invoice"
    ET.register_namespace("cac", NS["cac"])
    ET.register_namespace("cbc", NS["cbc"])
    ET.register_namespace("", "urn:oasis:names:specification:ubl:schema:xsd:%s-2" % root_name)
    root = ET.Element("{urn:oasis:names:specification:ubl:schema:xsd:%s-2}%s" % (root_name, root_name))
    _el(root, CBC + "CustomizationID", CUSTOMIZATION_ID)
    _el(root, CBC + "ProfileID", PROFILE_ID)
    _el(root, CBC + "ID", doc.number)
    _el(root, CBC + "IssueDate", doc.date.isoformat())
    if not credit and doc.due_date:
        _el(root, CBC + "DueDate", doc.due_date.isoformat())
    _el(root, CBC + ("CreditNoteTypeCode" if credit else "InvoiceTypeCode"), "381" if credit else "380")
    _el(root, CBC + "DocumentCurrencyCode", currency)
    if credit and doc.original_id:
        _el(_el(_el(root, CAC + "BillingReference"), CAC + "InvoiceDocumentReference"), CBC + "ID", doc.original.number)
    _party(root, "AccountingSupplierParty", cfg.legal_name, cfg.trn, cfg.address_line, cfg.city, cfg.country,
           cfg.peppol_participant_id, cfg.peppol_scheme)
    _party(root, "AccountingCustomerParty", party.name, party.tax_number, party.address)
    tax = _el(root, CAC + "TaxTotal")
    _el(tax, CBC + "TaxAmount", f"{doc.tax_total:.2f}", currencyID=currency)
    mon = _el(root, CAC + "LegalMonetaryTotal")
    _el(mon, CBC + "LineExtensionAmount", f"{doc.subtotal:.2f}", currencyID=currency)
    _el(mon, CBC + "TaxExclusiveAmount", f"{doc.subtotal:.2f}", currencyID=currency)
    _el(mon, CBC + "TaxInclusiveAmount", f"{doc.total:.2f}", currencyID=currency)
    _el(mon, CBC + "PayableAmount", f"{doc.total:.2f}", currencyID=currency)
    for i, it in enumerate(doc.items.all(), 1):
        line = _el(root, CAC + ("CreditNoteLine" if credit else "InvoiceLine"))
        _el(line, CBC + "ID", i)
        _el(line, CBC + ("CreditedQuantity" if credit else "InvoicedQuantity"), it.quantity)
        _el(line, CBC + "LineExtensionAmount", f"{it.net:.2f}", currencyID=currency)
        item = _el(line, CAC + "Item")
        _el(item, CBC + "Name", (it.description or "Item")[:200])
        cat = _el(item, CAC + "ClassifiedTaxCategory")
        _el(cat, CBC + "Percent", it.tax_rate)
        _el(_el(cat, CAC + "TaxScheme"), CBC + "ID", "VAT")
        _el(_el(line, CAC + "Price"), CBC + "PriceAmount", f"{it.unit_price:.2f}", currencyID=currency)
    xml = ET.tostring(root, encoding="unicode", xml_declaration=False)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml


def digest(xml):
    return hashlib.sha256(xml.encode("utf-8")).hexdigest()


def parse_incoming(text):
    """Read the few fields we need from a received UBL invoice / credit note. Refuses DTDs / entities and oversized input."""
    if len(text.encode("utf-8")) > MAX_INCOMING_BYTES:
        raise DomainError("The invoice file is too large.", "xml_too_large")
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
        raise DomainError("DTDs and entities are not allowed in an electronic invoice.", "xml_forbidden")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise DomainError("The file is not well-formed XML.", "xml_invalid")
    kind = {"Invoice": "invoice", "CreditNote": "credit_note"}.get(root.tag.rsplit("}", 1)[-1])
    if kind is None:
        raise DomainError("The XML is neither a UBL Invoice nor a CreditNote.", "xml_invalid")

    def find(path):
        e = root.find(path, {"cac": NS["cac"], "cbc": NS["cbc"]})
        return (e.text or "").strip() if e is not None else ""

    from datetime import date
    from decimal import Decimal, InvalidOperation

    try:
        issue = date.fromisoformat(find("cbc:IssueDate"))
        amount = Decimal(find("cac:LegalMonetaryTotal/cbc:PayableAmount"))
        tax = Decimal(find("cac:TaxTotal/cbc:TaxAmount") or "0")
    except (ValueError, InvalidOperation):
        raise DomainError("The invoice date or amounts are missing or invalid.", "xml_invalid")
    number = find("cbc:ID")
    supplier = find("cac:AccountingSupplierParty/cac:Party/cac:PartyLegalEntity/cbc:RegistrationName") or find(
        "cac:AccountingSupplierParty/cac:Party/cac:PartyName/cbc:Name")
    if not number or not supplier or not find("cbc:DocumentCurrencyCode"):
        raise DomainError("The invoice number, supplier name or currency is missing.", "xml_invalid")
    return {"kind": kind, "number": number[:64], "issue_date": issue, "supplier": supplier[:200], "amount": amount, "tax": tax,
            "currency": find("cbc:DocumentCurrencyCode")[:3]}
