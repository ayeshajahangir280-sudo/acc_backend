"""Wafeq adapter: request building, safety guards and response reading. No network: _http is replaced."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest import mock

from django.test import SimpleTestCase

from apps.core.errors import DomainError
from apps.einvoicing import providers, wafeq

KEY = {"api_key": "pk_test_dummy"}
A = wafeq.WafeqAdapter()


def cfg(env="sandbox", url=wafeq.BASE_URL, tin="1998000001"):
    return NS(environment=env, api_base_url=url, peppol_participant_id=tin, get_environment_display=lambda: env)


def item(rate="5", qty="2", price="50", net="100.00"):
    return NS(description="Bread", tax_rate=Decimal(rate), quantity=Decimal(qty), unit_price=Decimal(price), net=Decimal(net))


def doc(kind="invoice", items=None, tax_number="199920000000003", address="Shop 1, Sharjah Road, Dubai"):
    rows = items or [item()]
    return NS(pk=7, number="SI-000007", kind=kind, date=date(2026, 1, 10), due_date=date(2026, 2, 10),
              party=NS(name="Buyer LLC", address=address, tax_number=tax_number), items=NS(all=lambda: rows),
              original=NS(number="SI-000001", date=date(2026, 1, 1)))


GRANT = {"tin": "1998000001", "taxpayer_id": "txpay_1", "grant_id": "tgr_1", "scopes": ["invoices:write"], "revoked_at": None}
AED = NS(currency="AED")


class PayloadTests(SimpleTestCase):
    def test_invoice(self):
        b = wafeq.payload(AED, doc())
        self.assertEqual((b["invoice_number"], b["customer"]["address"]["country_subentity"], b["customer"]["vat_number"]),
                         ("SI-000007", "DXB", "199920000000003"))
        self.assertNotIn("id", b["customer"])

    def test_tin_routes_by_peppol_id(self):
        self.assertEqual(wafeq.payload(AED, doc(tax_number="1999200000"))["customer"]["id"], "0235:1999200000")

    def test_due_date_is_always_sent(self):
        d = doc()
        self.assertEqual(wafeq.payload(AED, d)["due_date"], "2026-02-10")
        d.due_date = None
        self.assertEqual(wafeq.payload(AED, d)["due_date"], "2026-01-10")

    def test_error_names_the_field(self):
        self.assertEqual(wafeq._errors({"detail": [{"loc": ["body", "due_date"], "msg": "Field required"}]}),
                         "due_date: Field required")

    def test_credit_note(self):
        self.assertEqual(wafeq.payload(AED, doc("return"), NS(external_id="inv_1"))["previous_document_id"], "inv_1")
        self.assertEqual(wafeq.payload(AED, doc("return"))["previous_invoice_number"], "SI-000001")

    def test_data_that_cannot_be_sent(self):
        for bad in (doc(address="Shop 1"), doc(tax_number=""), doc(items=[item(rate="0")]), doc(items=[item(net="90.00")])):
            with self.assertRaises(wafeq.Invalid):
                wafeq.payload(AED, bad)
        with self.assertRaises(wafeq.Invalid):
            wafeq.payload(NS(currency="USD"), doc())


class SafetyTests(SimpleTestCase):
    def test_key_mode_and_address_are_checked_before_any_request(self):
        with mock.patch.object(wafeq, "_http") as http:
            self.assertFalse(A.test_connection(cfg(), {"api_key": "pk_live_dummy"}).ok)
            self.assertFalse(A.test_connection(cfg("production"), KEY).ok)
            self.assertFalse(A.test_connection(cfg(url="https://evil.example/ae/v1"), KEY).ok)
            http.assert_not_called()

    def test_only_this_companys_taxpayer_is_used(self):
        with mock.patch.object(wafeq, "_http", return_value=(200, [GRANT])):
            self.assertTrue(A.test_connection(cfg(), KEY).ok)
            self.assertEqual(A.test_connection(cfg(tin="1998999999"), KEY).code, "no_taxpayer")

    def test_exchange_only_validates(self):
        with mock.patch.object(wafeq, "_http", side_effect=[(200, [GRANT]), (200, {"valid": True, "route": "delivery"})]) as http:
            self.assertTrue(A.test_exchange(cfg(), KEY).ok)
        self.assertIn(b'"due_date"', http.call_args_list[-1].args[3])
        self.assertTrue(http.call_args_list[-1].args[1].endswith("/invoices/validate"))


class ResponseTests(SimpleTestCase):
    def test_submission(self):
        r = A.read_submission(202, {"status": "queued", "document_id": "inv_1"})
        self.assertEqual((r.ok, r.external_id), (True, "inv_1"))
        self.assertTrue(A.read_submission(503, {}).retryable)
        r = A.read_submission(200, {"success": False, "status": "invalid", "validation_errors": [{"message": "Bad TRN"}]})
        self.assertEqual((r.ok, r.asp_status, r.message), (False, "rejected", "Bad TRN"))
        r = A.read_submission(401, {"detail": "no"})
        self.assertEqual((r.ok, r.retryable, r.asp_status), (False, False, ""))

    def test_status(self):
        r = A.read_status(200, {"delivery_status": "forwarded", "tdd_status": "reported"})
        self.assertEqual((r.ok, r.delivery_status, r.fta_status), (True, "ok", "ok"))
        self.assertEqual(A.read_status(200, {"delivery_status": "sent", "tdd_status": "reported"}).fta_status, "")
        self.assertEqual(A.read_status(200, {"delivery_status": "not_applicable", "tdd_status": "reported"}).fta_status, "ok")
        self.assertEqual(A.read_status(200, {"tdd_status": "rejected"}).fta_status, "rejected")

    def test_registered(self):
        self.assertIn("wafeq", providers.REGISTRY)
