"""Package payment through Stripe. Stripe itself is replaced by a test double; nothing here calls the network."""
import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.administration.models import AccountApproval
from apps.organizations.models import Organization
from apps.subscriptions.models import Subscription, SubscriptionPayment, UserPackage

from .test_administration import API, REG, Base, User


class FakeStripe:
    def __init__(self):
        self.calls, self.sessions, self.subs, self.invoices = [], {}, {}, {}

    def __call__(self, method, path, params=None):
        self.calls.append((method, path, params))
        if method == "POST" and path == "/checkout/sessions":
            return {"url": "https://checkout.stripe.test/pay"}
        kind, _, key = path.strip("/").rpartition("/")
        if method == "DELETE":
            return {}
        return {"checkout/sessions": self.sessions, "subscriptions": self.subs, "invoices": self.invoices}[kind][key]

    def paid(self, org, plan="starter", n=1, days=30, **extra):
        end = int(time.time()) + days * 86400
        sub = {"id": f"sub_{n}", "current_period_end": end, "latest_invoice": f"in_{n}"}
        self.subs[sub["id"]] = sub
        self.sessions[f"cs_{n}"] = {"id": f"cs_{n}", "status": "complete", "payment_status": "paid", "subscription": sub, "amount_total": 2900,
                                    "currency": "aed", "customer": "cus_1",
                                    "metadata": {"organization": str(org.pk), "plan": plan, "billing_period": "monthly"}, **extra}
        return f"cs_{n}"


@override_settings(STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x", FRONTEND_URL="https://app.test")
class BillingTests(Base):
    def setUp(self):
        super().setUp()
        self.stripe = FakeStripe()
        p = patch("apps.subscriptions.billing.api", self.stripe)
        p.start()
        self.addCleanup(p.stop)
        r = self.register()
        self.org = Organization.objects.get(pk=r.data["organization"])
        self.owner = User.objects.get(username="newbaker")
        self.c = self.as_user(self.owner, self.org)

    def confirm(self, session_id, client=None):
        return (client or self.c).post(f"{API}/billing/confirm/", {"session_id": session_id}, format="json")

    def webhook(self, event, secret="whsec_x", stamp=None):
        body = json.dumps(event).encode()
        t = str(int(stamp or time.time()))
        sig = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
        return APIClient().post(f"{API}/billing/webhook/", body, content_type="application/json", HTTP_STRIPE_SIGNATURE=f"t={t},v1={sig}")

    def status_of(self, path):
        return self.c.get(f"{API}/{path}").status_code

    def test_checkout_charges_the_listed_price_and_opens_nothing_by_itself(self):
        r = self.c.post(f"{API}/billing/checkout/", {"plan": "business", "billing_period": "annual"}, format="json")
        self.assertEqual((r.status_code, r.data["url"]), (200, "https://checkout.stripe.test/pay"), r.content)
        params = self.stripe.calls[-1][2]
        self.assertEqual((params["line_items[0][price_data][unit_amount]"], params["line_items[0][price_data][recurring][interval]"]), (59000, "year"))
        self.assertEqual(params["metadata[organization]"], str(self.org.pk))
        self.assertFalse(Subscription.objects.exists())
        self.assertEqual(self.status_of("sales/invoices/"), 403)
        row = UserPackage.objects.get(username="newbaker")
        self.assertEqual((row.package, row.status), ("Starter", "awaiting_payment"))

    def test_paid_checkout_opens_only_that_package_once_and_records_who_has_it(self):
        sid = self.stripe.paid(self.org)
        for _ in range(2):
            r = self.confirm(sid)
            self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((Subscription.objects.count(), SubscriptionPayment.objects.count()), (1, 1))
        for ok in ("sales/invoices/", "parties/", "einvoices/"):
            self.assertEqual(self.status_of(ok), 200, ok)
        for blocked in ("purchases/invoices/", "expenses/", "reports/profit-loss/", "reports/vat-summary/", "reports/aging/",
                        "reports/sales-summary/", "inventory/stock/", "vouchers/?type=journal", "recurring/?side=purchases"):
            self.assertEqual(self.status_of(blocked), 403, blocked)
        hidden = self.c.get(f"{API}/organizations/").data["results"][0]["plan_hidden"]
        for key in ("purchase_invoices", "inventory", "reports", "ledger", "users", "report:profit-loss"):
            self.assertIn(key, hidden)
        for key in ("sales_invoices", "contacts", "einvoicing", "settings"):
            self.assertNotIn(key, hidden)
        row = UserPackage.objects.get(username="newbaker")
        self.assertEqual((row.package, row.status, row.email), ("Starter", "active", "nb@example.com"))

    def test_unpaid_or_unknown_sessions_and_other_users_open_nothing(self):
        self.assertEqual(self.confirm(self.stripe.paid(self.org, payment_status="unpaid")).data["code"], "payment_incomplete")
        self.assertEqual(self.confirm("../customers").data["code"], "invalid_session")
        other = self.as_user(self.alice, self.bakery)
        self.assertEqual(self.confirm(self.stripe.paid(self.org, n=2), client=other).status_code, 403)
        self.assertFalse(Subscription.objects.exists())

    def test_an_organization_with_full_access_or_an_active_package_is_not_charged(self):
        r = self.as_user(self.alice, self.bakery).post(f"{API}/billing/checkout/", {"plan": "starter"}, format="json")
        self.assertEqual(r.data["code"], "already_subscribed")
        self.confirm(self.stripe.paid(self.org))
        self.assertEqual(self.c.post(f"{API}/billing/checkout/", {"plan": "premium"}, format="json").data["code"], "already_subscribed")

    @override_settings(STRIPE_SECRET_KEY="sk_live_x")
    def test_a_live_key_never_charges_an_unconfirmed_price(self):
        r = self.c.post(f"{API}/billing/checkout/", {"plan": "starter"}, format="json")
        self.assertEqual(r.data["code"], "plan_not_confirmed")

    @override_settings(STRIPE_SECRET_KEY="")
    def test_without_a_stripe_key_the_user_can_sign_in_but_nothing_is_charged(self):
        patch.stopall()  # the real client: it must refuse before making any network call
        self.assertEqual(self.login(REG["username"], REG["password"]).status_code, 200)
        r = self.c.post(f"{API}/billing/checkout/", {"plan": "starter"}, format="json")
        self.assertEqual(r.data["code"], "payments_not_configured", r.content)
        self.assertFalse(Subscription.objects.exists())

    def test_signed_webhooks_open_renew_and_cancel_and_unsigned_ones_do_nothing(self):
        sid = self.stripe.paid(self.org)
        event = {"type": "checkout.session.completed", "data": {"object": {"id": sid}}}
        self.assertEqual(self.webhook(event, secret="wrong").status_code, 403)
        self.assertEqual(self.webhook(event, stamp=time.time() - 3600).status_code, 403)
        self.assertFalse(Subscription.objects.exists())
        self.assertEqual(self.webhook(event).status_code, 200)
        first_end = Subscription.objects.get().current_period_end

        self.stripe.subs["sub_1"]["current_period_end"] += 30 * 86400
        self.stripe.invoices["in_2"] = {"id": "in_2", "status": "paid", "subscription": "sub_1", "amount_paid": 2900}
        paid = {"type": "invoice.paid", "data": {"object": {"id": "in_2"}}}
        for _ in range(2):
            self.assertEqual(self.webhook(paid).status_code, 200)
        self.assertEqual(Subscription.objects.get().current_period_end, first_end + timedelta(days=30))
        self.assertEqual(SubscriptionPayment.objects.count(), 2)

        self.webhook({"type": "customer.subscription.deleted", "data": {"object": {"id": "sub_1"}}})
        self.assertEqual(UserPackage.objects.get(username="newbaker").status, "cancelled")
        self.assertEqual(self.c.post(f"{API}/sales/invoices/", {}, format="json").data["code"], "subscription_inactive")

    def test_earlier_registrations_are_opened_with_the_package_they_chose(self):
        from importlib import import_module

        AccountApproval.objects.create(user=self.owner, status="pending")
        Organization.objects.filter(pk=self.org.pk).update(approval_status="pending", requested_plan="business")
        import_module("apps.subscriptions.migrations.0007_open_existing_registrations").open_existing(django_apps, None)
        self.org.refresh_from_db()
        self.assertEqual(self.org.approval_status, "approved")
        self.assertEqual(self.login(REG["username"], REG["password"]).status_code, 200)
        sub = Subscription.objects.get(organization=self.org)
        self.assertEqual((sub.plan.code, sub.current_period_end > timezone.localdate()), ("business", True))
        self.assertEqual(UserPackage.objects.get(username="newbaker").package, "Business")
        self.assertFalse(Subscription.objects.filter(organization=self.bakery).exists())  # unrestricted ones are left alone
        self.assertFalse(SubscriptionPayment.objects.exists())
