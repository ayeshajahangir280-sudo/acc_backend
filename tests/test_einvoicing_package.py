"""E-invoicing as its own package and as a paid add-on, details collected at registration, and setup by the platform team."""
from unittest.mock import patch

from django.test import override_settings

from apps.einvoicing.models import EInvoiceSettings
from apps.organizations.models import Organization
from apps.subscriptions import access
from apps.subscriptions.models import Subscription

from .test_administration import API, Base, User
from .test_billing import FakeStripe


@override_settings(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x", FRONTEND_URL="https://app.test")
class EInvoicingPackageTests(Base):
    def setUp(self):
        super().setUp()
        self.stripe = FakeStripe()
        p = patch("apps.subscriptions.billing.api", self.stripe)
        p.start()
        self.addCleanup(p.stop)

    def join(self, **kw):
        r = self.register(**kw)
        self.assertEqual(r.status_code, 201, r.content)
        org = Organization.objects.get(pk=r.data["organization"])
        return org, self.as_user(User.objects.get(username="newbaker"), org)

    def test_details_are_required_and_saved_whatever_the_package(self):
        self.assertEqual(self.register(trade_licence_no="").data["code"], "profile_incomplete")
        self.assertEqual(self.register(trn="12").data["code"], "invalid_trn")
        self.assertFalse(User.objects.filter(username="newbaker").exists())
        org, _ = self.join(plan="starter")
        cfg = EInvoiceSettings.objects.get(organization=org)
        self.assertEqual((cfg.trn, cfg.trade_licence_no, cfg.emirate), ("100000000000001", "TL-1001", "Dubai"))
        self.assertFalse(org.requested_einvoicing)
        self.assertEqual(self.register(username="x2", email="x2@example.com").data["code"], "identifier_in_use")

    def test_plan_plus_einvoicing_is_charged_as_two_lines_and_opens_both(self):
        org, c = self.join(plan="starter", einvoicing=True)
        r = c.post(f"{API}/billing/checkout/", {"plan": "starter", "billing_period": "monthly", "einvoicing": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        params = self.stripe.calls[-1][2]
        self.assertEqual([params[f"line_items[{n}][price_data][unit_amount]"] for n in (0, 1)], [2900, 8900])
        self.assertEqual(params["line_items[1][price_data][product_data][name]"], "E-Invoicing add-on")
        sid = self.stripe.paid(org, plan="starter")
        self.stripe.sessions[sid]["amount_total"] = 11800
        self.stripe.sessions[sid]["metadata"]["einvoicing"] = "1"
        self.assertEqual(c.post(f"{API}/billing/confirm/", {"session_id": sid}, format="json").status_code, 200)
        sub = Subscription.objects.get()
        self.assertEqual((sub.price, sub.einvoicing_addon, sub.einvoice_quota), (118, True, 15))
        self.assertIn("einvoicing", access.features_of(sub))

    def test_a_plan_alone_does_not_include_einvoicing(self):
        org, c = self.join(plan="starter")
        c.post(f"{API}/billing/checkout/", {"plan": "starter", "billing_period": "monthly"}, format="json")
        self.assertNotIn("line_items[1][quantity]", self.stripe.calls[-1][2])
        c.post(f"{API}/billing/confirm/", {"session_id": self.stripe.paid(org)}, format="json")
        self.assertIn("einvoicing", access.hidden(org))

    def test_einvoicing_can_be_bought_on_its_own(self):
        org, c = self.join(plan="einvoicing", billing_period="annual", einvoicing=True)
        r = c.post(f"{API}/billing/checkout/", {"plan": "einvoicing", "billing_period": "annual", "einvoicing": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        params = self.stripe.calls[-1][2]
        self.assertEqual(params["line_items[0][price_data][unit_amount]"], 89000)
        self.assertNotIn("line_items[1][quantity]", params)

    def test_the_platform_team_sets_it_up(self):
        org, c = self.join(plan="einvoicing")
        row = next(x for x in self.admin_client.get(f"{API}/platform/organizations/").data if x["id"] == org.pk)
        self.assertEqual((row["owner_name"], row["owner_email"], row["tax_profile"]["trade_licence_no"]), ("New Baker", "nb@example.com", "TL-1001"))
        url = f"{API}/platform/organizations/{org.pk}/einvoicing/"
        self.assertEqual(c.get(url).status_code, 403)
        r = self.admin_client.get(url)
        self.assertEqual((r.status_code, r.data["settings"]["legal_name"]), (200, "New Bakery LLC"), r.content)
        r = self.admin_client.post(f"{url}save/", {"peppol_scheme": "0235", "peppol_participant_id": "1000000000"}, format="json")
        self.assertEqual(r.data["settings"]["peppol_participant_id"], "1000000000", r.content)
