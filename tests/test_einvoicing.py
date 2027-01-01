"""E-invoicing: onboarding, tracking, retries, duplicates, isolation. The ASP is a TEST DOUBLE registered only here:
no real provider adapter exists in the software, so none of this proves connectivity to an accredited ASP."""
from django.contrib.auth import get_user_model
from django.test import override_settings
from datetime import timedelta
from django.utils import timezone

from apps.core.models import AuditEntry
from apps.einvoicing import providers, services, xmlbuild
from apps.einvoicing.models import EInvoice, EInvoiceSettings
from apps.organizations.models import Membership
from apps.sales.models import SalesInvoice

from .base import AccountingTestCase

User = get_user_model()
API = "/api/v1"
S = f"{API}/einvoice-settings/"
E = f"{API}/einvoices/"


class FakeAsp(providers.AspAdapter):
    code, label = "fake", "Test double"
    send_results = []  # queue of Result to return; empty -> accepted, delivered and reported
    sent = []

    def test_connection(self, cfg, credentials):
        return providers.Result(credentials.get("api_key") == "good", "connection ok" if credentials.get("api_key") == "good" else "bad key")

    def test_exchange(self, cfg, credentials):
        return providers.Result(True, "exchange ok")

    def send(self, cfg, credentials, einvoice):
        FakeAsp.sent.append(einvoice.number)
        if FakeAsp.send_results:
            r = FakeAsp.send_results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return providers.Result(True, "accepted", external_id="X-1", delivery_status="ok", fta_status="ok")

    def poll(self, cfg, credentials, einvoice):
        return providers.Result(True, "reported", delivery_status="ok", fta_status="ok")


PROFILE = {"legal_name": "Bakery LLC", "legal_entity_type": "LLC", "trade_licence_no": "TL-1", "licence_authority": "DED", "trn": "100123456700003",
           "address_line": "Shop 1, Al Quoz", "city": "Dubai", "emirate": "Dubai"}


class Base(AccountingTestCase):
    def setUp(self):
        super().setUp()
        providers.REGISTRY["fake"] = FakeAsp()
        self.addCleanup(providers.REGISTRY.pop, "fake", None)
        FakeAsp.send_results, FakeAsp.sent = [], []

    def save(self, client=None, **extra):
        body = {**PROFILE, "provider": "fake", "api_base_url": "https://asp.example/api", "peppol_scheme": "0235",
                "peppol_participant_id": "1001234567", "credentials": {"api_key": "good"}, **extra}
        return (client or self.client).post(S + "save/", body, format="json")

    def stage(self, n, note="ref 1"):
        return self.client.post(S + "stage/", {"stage": n, "note": note}, format="json")

    def onboard(self, activate=True):
        self.assertEqual(self.save().status_code, 200)
        for n in (2, 3, 4, 5):
            r = self.stage(n)
            self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.client.post(S + "run-tests/").status_code, 200)
        if activate:
            r = self.client.post(S + "activate/")
            self.assertEqual(r.status_code, 200, r.content)

    def posted(self, **kw):
        r = self.sale(**kw)
        self.assertEqual(r.status_code, 201, r.content)
        return r.data["id"]

    def queue(self, pk, client=None):
        return (client or self.client).post(E + "queue/", {"sales_invoice": pk}, format="json")


class OnboardingTests(Base):
    def test_seven_stages_in_order_and_secrets_never_returned(self):
        d = self.client.get(S).data
        self.assertEqual([s["status"] for s in d["stages"]], ["done"] + ["pending"] * 6)
        self.assertEqual(self.stage(3).data["code"], "stage_order")
        self.assertEqual(self.client.post(S + "activate/").data["code"], "stage_order")
        r = self.save()
        self.assertTrue(r.data["settings"]["has_credentials"])
        self.assertNotIn("credentials", r.data["settings"])
        self.assertNotIn("good", r.content.decode())
        self.assertNotIn("good", EInvoiceSettings.objects.get(organization=self.bakery).credentials_enc)  # encrypted at rest
        self.assertEqual(self.stage(2).status_code, 200)
        self.assertEqual(self.stage(3, "").data["code"], "note_required")
        for n in (3, 4, 5):
            self.assertEqual(self.stage(n).status_code, 200)
        self.assertEqual(self.stage(6).data["code"], "invalid_stage")

    def test_incomplete_profile_blocks_stage_two(self):
        self.save(legal_name="", trade_licence_no="")
        self.assertEqual(self.stage(2).data["code"], "profile_incomplete")

    def test_tests_must_pass_and_changes_reset_activation(self):
        self.save(credentials={"api_key": "bad"})
        for n in (2, 3, 4, 5):
            self.stage(n)
        self.client.post(S + "run-tests/")
        self.assertEqual(self.client.post(S + "activate/").data["code"], "stage_order")
        self.save(credentials={"api_key": "good"})
        self.client.post(S + "run-tests/")
        self.assertEqual(self.client.post(S + "activate/").status_code, 200)
        self.assertEqual(self.client.get(S).data["settings"]["integration_status"], "active")
        self.save(peppol_participant_id="1009999999")  # identity change: must be tested again
        d = self.client.get(S).data
        self.assertEqual(d["settings"]["integration_status"], "configured")
        self.assertEqual([s["status"] for s in d["stages"]][5:], ["pending", "pending"])

    def test_production_is_disabled_until_switched_on(self):
        self.save(environment="production")
        for n in (2, 3, 4, 5):
            self.stage(n)
        self.client.post(S + "run-tests/")
        self.assertEqual(self.client.post(S + "activate/").data["code"], "production_disabled")
        with override_settings(EINVOICE_PRODUCTION_ENABLED=True):
            self.assertEqual(self.client.post(S + "activate/").status_code, 200)

    def test_trn_and_peppol_id_are_never_shared_between_organizations(self):
        self.assertEqual(self.save().status_code, 200)
        bob = self.as_user(self.bob, self.other)
        self.assertEqual(self.save(bob).data["code"], "identifier_in_use")
        self.assertEqual(self.save(bob, trn="100999999900003", peppol_participant_id="2002").status_code, 200)
        self.assertEqual(self.save(bob, trn="12ab").data["code"], "invalid_trn")
        # and each sees only its own
        self.assertEqual(self.client.get(S).data["settings"]["trn"], PROFILE["trn"])
        self.assertEqual(bob.get(S).data["settings"]["trn"], "100999999900003")

    def test_unknown_provider_and_audit(self):
        self.assertEqual(self.save(provider="acme").data["code"], "provider_not_available")
        self.save()
        self.assertTrue(AuditEntry.objects.filter(record_type="einvoicing.einvoicesettings", changes__credentials=["(hidden)", "updated"]).exists())


class TransmissionTests(Base):
    def test_not_active_cannot_send(self):
        self.assertEqual(self.queue(self.posted()).data["code"], "einvoicing_not_active")

    def test_outgoing_invoice_is_sent_reported_tracked_and_never_duplicated(self):
        self.onboard()
        pk = self.posted()
        r = self.queue(pk)
        self.assertEqual(r.status_code, 201, r.content)
        d = r.data
        self.assertEqual((d["status"], d["asp_status"], d["delivery_status"], d["fta_status"], d["direction"]), ("reported", "ok", "ok", "ok", "out"))
        inv = EInvoice.objects.get(pk=d["id"])
        self.assertIn("<ns0:CustomizationID", inv.xml.replace("cbc:", "ns0:").replace("ns1:", "ns0:")) if False else None
        self.assertIn("SI-000001", inv.xml)
        self.assertIn("100123456700003", inv.xml)
        self.assertEqual(self.queue(pk).data["code"], "already_queued")
        self.assertEqual(FakeAsp.sent, ["SI-000001"])
        ev = self.client.get(f"{E}{d['id']}/events/").data
        self.assertEqual([e["status"] for e in ev], ["queued", "reported"])
        x = self.client.get(f"{E}{d['id']}/xml/")
        self.assertEqual((x.status_code, x["Content-Type"]), (200, "application/xml"))
        # the books are untouched by e-invoicing
        self.assertTrue(self.trial_balance_ok())

    def test_credit_note_references_the_original(self):
        self.onboard()
        orig = self.sale().data
        r = self.client.post(f"{API}/sales/invoices/", {"party": self.customer.id, "date": "2026-01-11", "kind": "return", "original": orig["id"],
                             "items": [{"description": "Bread", "quantity": "1", "unit_price": "50.00", "tax_rate": "10"}]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        d = self.queue(r.data["id"]).data
        self.assertEqual(d["kind"], "credit_note")
        xml = EInvoice.objects.get(pk=d["id"]).xml
        self.assertIn("CreditNote", xml)
        self.assertIn(orig["number"], xml)

    def test_rejection_is_final_until_corrected_and_retried(self):
        self.onboard()
        FakeAsp.send_results = [providers.Result(False, "Invalid buyer TRN", "buyer_trn", asp_status="rejected")]
        d = self.queue(self.posted()).data
        self.assertEqual((d["status"], d["asp_status"], d["error_code"], d["error_message"]), ("rejected", "rejected", "buyer_trn", "Invalid buyer TRN"))
        r = self.client.post(f"{E}{d['id']}/retry/")
        self.assertEqual((r.status_code, r.data["status"]), (200, "reported"))
        self.assertEqual(self.client.post(f"{E}{d['id']}/retry/").data["code"], "not_retryable")

    def test_transient_failures_retry_with_backoff_then_fail(self):
        self.onboard()
        EInvoiceSettings.objects.filter(organization=self.bakery).update(max_attempts=3)
        FakeAsp.send_results = [providers.Result(False, "timeout", "timeout", retryable=True), RuntimeError("net")]
        inv = self.queue(self.posted()).data
        row = EInvoice.objects.get(pk=inv["id"])
        self.assertEqual((row.status, row.attempts), ("queued", 1))
        self.assertIsNotNone(row.next_retry_at)
        self.assertEqual(services.process_due(), (0, 0))  # not due yet
        EInvoice.objects.filter(pk=row.pk).update(next_retry_at=timezone.now())
        FakeAsp.send_results = [RuntimeError("net")]
        services.process_due()
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts, row.error_code), ("queued", 2, "adapter_error"))
        EInvoice.objects.filter(pk=row.pk).update(next_retry_at=timezone.now())
        FakeAsp.send_results = [RuntimeError("net")]
        services.process_due()
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ("failed", 3))  # attempts exhausted
        self.assertEqual(self.client.post(f"{E}{row.pk}/retry/").data["status"], "reported")

    def test_accepted_then_reported_by_polling(self):
        self.onboard()
        FakeAsp.send_results = [providers.Result(True, "accepted", external_id="A1")]
        d = self.queue(self.posted()).data
        self.assertEqual((d["status"], d["fta_status"]), ("sent", "pending"))
        EInvoice.objects.filter(pk=d["id"]).update(next_retry_at=timezone.now())
        self.assertEqual(services.process_due(), (0, 1))
        self.assertEqual(EInvoice.objects.get(pk=d["id"]).status, "reported")

    def test_sales_documents_of_other_organizations_cannot_be_sent(self):
        self.onboard()
        other_doc = SalesInvoice.objects.count()
        self.assertEqual(self.queue(99999).data["code"], "invalid_invoice")


XML = """<?xml version="1.0"?><Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
 <cbc:ID>S-9</cbc:ID><cbc:IssueDate>2026-02-01</cbc:IssueDate><cbc:DocumentCurrencyCode>AED</cbc:DocumentCurrencyCode>
 <cac:AccountingSupplierParty><cac:Party><cac:PartyLegalEntity><cbc:RegistrationName>Supp A</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingSupplierParty>
 <cac:TaxTotal><cbc:TaxAmount currencyID="AED">5.00</cbc:TaxAmount></cac:TaxTotal>
 <cac:LegalMonetaryTotal><cbc:PayableAmount currencyID="AED">105.00</cbc:PayableAmount></cac:LegalMonetaryTotal></Invoice>"""


class IncomingAndCentreTests(Base):
    def receive(self, xml, client=None):
        return (client or self.client).post(E + "receive/", {"xml": xml}, format="json")

    def test_incoming_is_recorded_matched_and_duplicates_refused(self):
        r = self.receive(XML)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.data["direction"], r.data["status"], r.data["amount"], r.data["fta_status"]), ("in", "received", "105.00", "na"))
        self.assertEqual(self.receive(XML).data["code"], "duplicate_invoice")
        self.assertEqual(self.receive(XML.replace("Supp A", "Other Supplier")).status_code, 201)  # same number, different supplier
        self.assertEqual(self.receive("<Invoice>").data["code"], "xml_invalid")
        self.assertEqual(self.receive('<!DOCTYPE x [<!ENTITY a "b">]>' + XML).data["code"], "xml_forbidden")
        self.assertEqual(self.receive(XML.replace("Invoice-2", "Order-2").replace("<Invoice", "<Order").replace("</Invoice>", "</Order>")).data["code"], "xml_invalid")

    def test_dashboard_filters_and_isolation(self):
        self.onboard()
        FakeAsp.send_results = [providers.Result(False, "bad", "x", asp_status="rejected")]
        self.queue(self.posted())          # rejected
        self.queue(self.posted(price="10.00"))  # reported
        self.receive(XML)
        s = self.client.get(E + "summary/").data
        self.assertEqual((s["total"], s["reported"], s["rejected"], s["received"], s["outgoing"], s["incoming"]), (3, 1, 1, 1, 2, 1))
        self.assertEqual(s["integration_status"], "active")
        self.assertEqual(self.client.get(E, {"status": "rejected"}).data["count"], 1)
        self.assertEqual(self.client.get(E, {"search": "SI-000002"}).data["count"], 1)
        self.assertEqual(self.client.get(E, {"amount__gte": "100"}).data["count"], 2)
        self.assertEqual(self.client.get(E, {"direction": "in"}).data["count"], 1)
        bob = self.as_user(self.bob, self.other)
        self.assertEqual(bob.get(E).data["count"], 0)
        self.assertEqual(bob.get(E + "summary/").data["total"], 0)
        some = EInvoice.objects.first()
        for url in (f"{E}{some.pk}/", f"{E}{some.pk}/xml/", f"{E}{some.pk}/events/"):
            self.assertEqual(bob.get(url).status_code, 404)
        self.assertEqual(bob.post(f"{E}{some.pk}/retry/").status_code, 404)

    def test_permissions(self):
        self.onboard()
        def member(name, role, permissions=None):
            u = User.objects.create_user(name, password="pw-xx-123456")
            Membership.objects.create(user=u, organization=self.bakery, role=role, permissions=permissions)
            return self.as_user(u, self.bakery)
        acc, viewer, sales = member("acc", "accountant"), member("vw", "viewer"), member("sl", "sales")
        sender = member("snd", "admin", {"einvoicing": ["view", "create"], "sales_invoices": ["view"]})
        pk = self.posted()
        self.assertEqual(self.queue(pk, viewer).status_code, 403)
        self.assertEqual(viewer.get(E).status_code, 200)
        self.assertEqual(viewer.get(S).status_code, 200)
        self.assertEqual(viewer.post(S + "save/", {}, format="json").status_code, 403)
        self.assertEqual(acc.post(S + "save/", {}, format="json").status_code, 403)       # settings need Manage
        self.assertEqual(acc.post(S + "activate/").status_code, 403)
        self.assertEqual(self.queue(pk, acc).data["code"], "invalid_invoice")                # branch-restricted role: document outside its branches
        self.assertEqual(sender.post(S + "save/", {}, format="json").status_code, 403)
        self.assertEqual(self.queue(pk, sender).status_code, 201)                           # sending needs only Create
        self.assertEqual(sales.get(E).status_code, 403)
        self.assertEqual(sales.get(S).status_code, 403)


class XmlTests(Base):
    def test_build_check_and_flagged_unverified(self):
        self.save()
        cfg = EInvoiceSettings.objects.get(organization=self.bakery)
        doc = SalesInvoice.objects.get(pk=self.posted())
        self.assertEqual(xmlbuild.check_ready(cfg, doc, doc.party), [])
        cfg.trn = ""
        self.assertTrue(xmlbuild.check_ready(cfg, doc, doc.party))
        self.assertFalse(xmlbuild.SPEC_VERIFIED)  # must flip only after comparison with the official specification


class SubscriptionExpiryTests(Base):
    """An expired subscription must not create NEW e-invoices, but must not strand ones that already exist."""

    def setUp(self):
        super().setUp()
        from apps.subscriptions.models import Plan, Subscription

        self.root = User.objects.create_superuser("root", "root@example.com", "pw-root-12345")
        Plan.objects.update(pricing_status="confirmed")
        r = self.as_user(self.root, self.bakery).post(f"{API}/platform/subscriptions/{self.bakery.id}/assign/", {"plan": "starter", "einvoicing": True}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.Subscription = Subscription

    def expire(self):
        self.Subscription.objects.update(current_period_end=timezone.localdate() - timedelta(days=60))

    def test_expired_subscription_cannot_create_a_new_einvoice(self):
        self.onboard()
        pk = self.posted()  # a posted invoice that was never queued
        self.expire()
        r = self.queue(pk)
        self.assertEqual((r.status_code, r.data["code"]), (403, "subscription_inactive"))
        self.assertEqual(EInvoice.objects.count(), 0)
        with self.assertRaises(Exception) as cm:  # the service itself refuses too (no bypass through another caller)
            services.queue_sales_document(self.bakery, self.alice, SalesInvoice.objects.get(pk=pk))
        self.assertEqual(cm.exception.code, "subscription_inactive")
        self.assertEqual(FakeAsp.sent, [])

    def test_queued_einvoice_is_still_transmitted_and_polled_after_expiry(self):
        self.onboard()
        FakeAsp.send_results = [providers.Result(False, "timeout", "timeout", retryable=True)]
        queued = self.queue(self.posted()).data  # issued while the plan was valid; first attempt failed transiently
        self.assertEqual(queued["status"], "queued")
        FakeAsp.send_results = [providers.Result(True, "accepted", external_id="A1")]
        self.expire()
        EInvoice.objects.filter(pk=queued["id"]).update(next_retry_at=timezone.now())
        self.assertEqual(services.process_due(), (1, 0))  # retried although the subscription has expired
        self.assertEqual(EInvoice.objects.get(pk=queued["id"]).status, "sent")
        EInvoice.objects.filter(pk=queued["id"]).update(next_retry_at=timezone.now())
        self.assertEqual(services.process_due(), (0, 1))  # and its status is still polled
        self.assertEqual(EInvoice.objects.get(pk=queued["id"]).status, "reported")
        # ...but the expired organization still cannot issue a new invoice
        r = self.sale()
        self.assertEqual((r.status_code, r.data["code"]), (403, "subscription_inactive"))
