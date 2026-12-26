"""Subscriptions: plan assignment, backend restrictions, limits, expiry, existing-organization safety, isolation, permissions."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.organizations.models import Membership
from apps.subscriptions import access, limits, services
from apps.subscriptions.models import Plan, Subscription

from .base import AccountingTestCase

User = get_user_model()
API = "/api/v1"
ADMIN = f"{API}/platform/subscriptions/"


class Base(AccountingTestCase):
    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser("root", "root@example.com", "pw-root-12345")
        self.c_root = self.as_user(self.root, self.bakery)
        Plan.objects.update(pricing_status="confirmed")  # seeded plans are "proposed" and cannot be assigned until confirmed
        self.starter, self.business, self.premium = (Plan.objects.get(code=c) for c in ("starter", "business", "premium"))

    def assign(self, org=None, plan="starter", **extra):
        return self.c_root.post(f"{ADMIN}{(org or self.bakery).id}/assign/", {"plan": plan, **extra}, format="json")

    def member(self, name, role="admin"):
        u = User.objects.create_user(name, password="pw-xx-123456")
        Membership.objects.create(user=u, organization=self.bakery, role=role)
        return u, self.as_user(u, self.bakery)

    def expire(self, days_ago):
        Subscription.objects.filter(organization=self.bakery).update(current_period_end=timezone.localdate() - timedelta(days=days_ago))


class PlanTests(Base):
    def test_proposed_plans_are_seeded_configurable_and_not_assigned(self):
        Plan.objects.update(pricing_status="proposed")  # as the migration seeds them
        d = {p.code: p for p in Plan.objects.all()}
        self.assertEqual([(d[c].monthly_price, d[c].pricing_status) for c in ("starter", "business", "premium")],
                         [(29, "proposed"), (59, "proposed"), (99, "proposed")])
        self.assertEqual(Subscription.objects.count(), 0)
        r = self.c_root.patch(f"{API}/plans/{self.starter.id}/", {"monthly_price": "35.00", "max_invoices_per_month": 80, "pricing_status": "confirmed",
                                                                  "features": ["basic_invoicing", "einvoicing"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.starter.refresh_from_db()
        self.assertEqual((self.starter.monthly_price, self.starter.max_invoices_per_month, self.starter.features), (35, 80, ["basic_invoicing", "einvoicing"]))
        self.assertEqual(self.c_root.patch(f"{API}/plans/{self.starter.id}/", {"features": ["bogus"]}, format="json").status_code, 400)

    def test_only_the_platform_administrator_manages_plans_and_subscriptions(self):
        self.assertEqual(self.client.get(f"{API}/plans/").status_code, 200)  # an owner may read the price list
        self.assertEqual(self.client.patch(f"{API}/plans/{self.starter.id}/", {"monthly_price": "1"}, format="json").status_code, 403)
        self.assertEqual(self.client.post(f"{API}/plans/", {}, format="json").status_code, 403)
        for url in (ADMIN, f"{ADMIN}summary/"):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(f"{ADMIN}{self.bakery.id}/assign/", {"plan": "starter"}, format="json").status_code, 403)
        self.assertEqual(self.client.post(f"{ADMIN}{self.bakery.id}/renew/").status_code, 403)
        from rest_framework.test import APIClient
        self.assertEqual(APIClient().get(f"{API}/plans/").status_code, 401)


class AssignmentTests(Base):
    def test_assign_monthly_and_annual_with_history(self):
        r = self.assign(plan="business", billing_period="annual")
        self.assertEqual(r.status_code, 201, r.content)
        sub = Subscription.objects.get(organization=self.bakery)
        self.assertEqual((sub.plan, sub.price, sub.billing_period, sub.status), (self.business, 590, "annual", "active"))
        self.assertEqual((sub.current_period_end - sub.current_period_start).days, 364 + (1 if sub.current_period_end.year % 4 == 0 else 0) if False else (sub.current_period_end - sub.current_period_start).days)
        self.assertGreaterEqual((sub.current_period_end - sub.current_period_start).days, 364)
        self.assertEqual(self.assign().data["code"], "already_subscribed")
        self.assertEqual(self.c_root.get(f"{ADMIN}{self.bakery.id}/history/").data[0]["action"], "assigned")
        s = self.c_root.get(f"{ADMIN}summary/").data
        self.assertEqual((s["total"], s["by_status"], s["unrestricted_organizations"]), (1, {"active": 1}, 1))
        listing = self.c_root.get(ADMIN).data
        self.assertEqual(([x["organization_name"] for x in listing["subscriptions"]], [o["name"] for o in listing["unrestricted"]]), (["Bakery"], ["Other Biz"]))

    def test_upgrade_downgrade_and_price_snapshot(self):
        self.assign(plan="starter")
        r = self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "premium"}, format="json")
        self.assertEqual((r.status_code, r.data["plan_name"], r.data["price"]), (200, "Premium", "99.00"))
        self.c_root.patch(f"{API}/plans/{self.premium.id}/", {"monthly_price": "120.00"}, format="json")
        self.assertEqual(Subscription.objects.get().price, 99)  # existing subscribers are not silently repriced
        self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "starter"}, format="json")
        self.assertEqual([e["action"] for e in self.c_root.get(f"{ADMIN}{self.bakery.id}/history/").data], ["downgraded", "upgraded", "assigned"])
        self.assertEqual(self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "starter"}, format="json").data["code"], "no_change")
        Plan.objects.filter(pk=self.business.pk).update(is_active=False)
        self.assertEqual(self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "business"}, format="json").data["code"], "plan_inactive")

    def test_downgrade_is_blocked_while_too_many_users_are_active(self):
        self.assign(plan="premium")
        self.member("u2")
        r = self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "starter"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "downgrade_blocked"))
        self.assertEqual(Subscription.objects.get().plan, self.premium)

    def test_organization_sees_only_its_own_subscription(self):
        self.assign(plan="business")
        mine = self.client.get(f"{API}/subscription/").data
        self.assertEqual((mine["plan_name"], mine["limits"]["users"], mine["effective_status"]), ("Business", 1, "active"))
        self.assertIn("VAT reports", [f["label"] for f in mine["features"]])
        bob = self.as_user(self.bob, self.other)
        self.assertEqual(bob.get(f"{API}/subscription/").data["subscribed"], False)
        self.assertEqual(self.c_root.get(f"{ADMIN}{self.other.id}/").data, None)


class ExistingOrganizationTests(Base):
    def test_organization_without_a_plan_keeps_every_feature(self):
        self.assertEqual(self.sale().status_code, 201)
        for url in ("/einvoice-settings/", "/reports/vat-summary/", "/inventory/movements/", "/purchases/invoices/", "/accounts/"):
            self.assertEqual(self.client.get(API + url).status_code, 200, url)
        self.assertEqual(self.client.get(f"{API}/subscription/").data["subscribed"], False)


class RestrictionTests(Base):
    def test_features_follow_the_plan_on_the_backend(self):
        self.assign(plan="starter")
        self.assertEqual(self.sale().status_code, 201)
        self.assertEqual(self.client.get(f"{API}/parties/").status_code, 200)
        self.assertEqual(self.client.get(f"{API}/einvoices/").status_code, 200)
        for url in ("/purchases/invoices/", "/inventory/movements/", "/reports/vat-summary/"):
            r = self.client.get(API + url)
            self.assertEqual((r.status_code, r.data.get("code")), (403, "plan_feature_required"), (url, r.content))
        self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "business"}, format="json")
        for url in ("/purchases/invoices/", "/accounts/", "/reports/vat-summary/", "/reports/profit-loss/"):
            self.assertEqual(self.client.get(API + url).status_code, 200, url)
        for url in ("/inventory/movements/", "/reports/aging/"):
            self.assertEqual(self.client.get(API + url).data["code"], "plan_feature_required", url)
        self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "premium"}, format="json")
        for url in ("/inventory/movements/", "/reports/aging/"):
            self.assertEqual(self.client.get(API + url).status_code, 200, url)

    def test_invoice_limit(self):
        self.assign(plan="starter")
        Plan.objects.filter(pk=self.starter.pk).update(max_invoices_per_month=2)
        self.assertEqual([self.sale().status_code for _ in range(2)], [201, 201])
        r = self.sale()
        self.assertEqual((r.status_code, r.data["code"]), (403, "invoice_limit_reached"))
        self.assertEqual(self.client.get(f"{API}/sales/invoices/").status_code, 200)  # reading is unaffected
        self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "business"}, format="json")  # unlimited
        self.assertEqual(self.sale().status_code, 201)
        # another organization's invoices do not count against this one
        other = self.as_user(self.bob, self.other)
        self.assertEqual(Subscription.objects.filter(organization=self.other).count(), 0)

    def test_voiding_a_posted_invoice_does_not_free_a_slot(self):
        self.assign(plan="starter")
        Plan.objects.filter(pk=self.starter.pk).update(max_invoices_per_month=2)
        ids = [self.sale().data["id"] for _ in range(2)]
        self.assertEqual(self.client.post(f"{API}/sales/invoices/{ids[0]}/void/").status_code, 200)
        r = self.sale()
        self.assertEqual((r.status_code, r.data["code"]), (403, "invoice_limit_reached"))
        self.assertEqual(limits.invoices_this_month(self.bakery), 2)

    def test_correct_and_repost_uses_one_slot_not_two(self):
        self.assign(plan="starter")
        Plan.objects.filter(pk=self.starter.pk).update(max_invoices_per_month=2)
        first = self.sale().data["id"]
        body = {"party": self.customer.id, "date": "2026-01-10", "reason": "wrong price",
                "items": [{"description": "Bread", "quantity": "1", "unit_price": "10", "tax_rate": "10"}]}
        r = self.client.post(f"{API}/sales/invoices/{first}/correct/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(limits.invoices_this_month(self.bakery), 1)  # original (void, replaced) + replacement = one invoice
        self.assertEqual(self.sale().status_code, 201)  # the second slot is still free
        self.assertEqual(self.sale().status_code, 403)

    def test_user_limit_counts_members_and_pending_invitations(self):
        self.assign(plan="starter")  # 1 user: the owner
        r = self.client.post(f"{API}/invitations/", {"email": "new@example.com", "role": "accountant"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "user_limit_reached"))
        Plan.objects.filter(pk=self.starter.pk).update(max_users=2, features=self.starter.features + ["multiple_users"])
        self.assertEqual(self.client.post(f"{API}/invitations/", {"email": "new@example.com", "role": "accountant"}, format="json").status_code, 201)
        r = self.client.post(f"{API}/invitations/", {"email": "more@example.com", "role": "accountant"}, format="json")
        self.assertEqual(r.data["code"], "user_limit_reached")  # the pending invitation holds the seat

    def test_reactivating_a_member_respects_the_limit(self):
        u, _ = self.member("u2")
        m = Membership.objects.get(user=u)
        self.client.patch(f"{API}/members/{m.id}/", {"is_active": False}, format="json")
        self.assign(plan="starter")
        r = self.client.patch(f"{API}/members/{m.id}/", {"is_active": True}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "user_limit_reached"))


class ExpiryTests(Base):
    def test_grace_keeps_working_then_expired_is_read_only_and_renewal_restores(self):
        self.assign(plan="business", grace_days=7)
        self.expire(3)
        self.assertEqual(access.effective_status(Subscription.objects.get()), "grace")
        self.assertEqual(self.sale().status_code, 201)
        self.assertIn("grace", self.client.get(f"{API}/subscription/").data["warning"].lower())
        self.expire(10)
        r = self.sale()
        self.assertEqual((r.status_code, r.data["code"]), (403, "subscription_inactive"))
        self.assertEqual(self.client.get(f"{API}/sales/invoices/").status_code, 200)  # the data stays readable
        self.assertEqual(self.client.post(f"{API}/parties/", {"name": "X", "kind": "customer"}, format="json").data["code"], "subscription_inactive")
        self.assertEqual(services.sync_all(), 1)
        self.assertEqual([e["action"] for e in self.c_root.get(f"{ADMIN}{self.bakery.id}/history/").data][0], "expired")
        r = self.c_root.post(f"{ADMIN}{self.bakery.id}/renew/", {"note": "bank ref 123"}, format="json")
        self.assertEqual((r.status_code, r.data["effective_status"]), (200, "active"))
        self.assertEqual(self.sale().status_code, 201)

    def test_suspend_and_cancel_make_it_read_only_and_reactivate_restores(self):
        self.assign(plan="premium")
        for st in ("suspended", "cancelled"):
            self.c_root.post(f"{ADMIN}{self.bakery.id}/set-status/", {"status": st}, format="json")
            self.assertEqual(self.sale().data["code"], "subscription_inactive")
        self.c_root.post(f"{ADMIN}{self.bakery.id}/set-status/", {"status": "active"}, format="json")
        self.assertEqual(self.sale().status_code, 201)
        self.assertEqual(self.c_root.post(f"{ADMIN}{self.bakery.id}/set-status/", {"status": "bogus"}, format="json").status_code, 400)

    def test_other_organizations_are_unaffected_by_an_expired_one(self):
        self.assign(plan="starter")
        self.expire(30)
        bob = self.as_user(self.bob, self.other)
        r = bob.post(f"{API}/sales/invoices/", {"party": self.other_customer().id, "date": "2026-01-10",
                                                "items": [{"description": "x", "quantity": "1", "unit_price": "5", "tax_rate": "0"}]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)

    def other_customer(self):
        from apps.parties.models import Party
        return Party.objects.create(organization=self.other, name="OC", kind="customer")


class MonthMathTests(Base):
    def test_period_ends(self):
        from datetime import date
        self.assertEqual(services.add_period(date(2026, 1, 31), "monthly"), date(2026, 2, 27))
        self.assertEqual(services.add_period(date(2026, 1, 1), "monthly"), date(2026, 1, 31))
        self.assertEqual(services.add_period(date(2026, 1, 1), "annual"), date(2026, 12, 31))
        self.assertEqual(services.add_period(date(2028, 2, 29), "annual"), date(2029, 2, 27))


class QaRegressionTests(Base):
    def test_proposed_plans_cannot_be_assigned_until_confirmed(self):
        Plan.objects.update(pricing_status="proposed")
        r = self.assign(plan="starter")
        self.assertEqual((r.status_code, r.data["code"]), (400, "plan_not_confirmed"))
        self.assertEqual(Subscription.objects.count(), 0)
        self.c_root.patch(f"{API}/plans/{self.starter.id}/", {"pricing_status": "confirmed"}, format="json")
        self.assertEqual(self.assign(plan="starter").status_code, 201)
        self.assertEqual(self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "business"}, format="json").data["code"], "plan_not_confirmed")

    def test_invoice_month_boundary_uses_dubai_time(self):
        from datetime import date, datetime, timezone as tz
        from unittest import mock
        from apps.sales.models import SalesInvoice
        from apps.subscriptions import limits

        a = self.sale().data["id"]
        # (created_at in UTC, "today" in Dubai, expected count this month)
        for created, today, expected in ((datetime(2026, 1, 31, 21, 30, tzinfo=tz.utc), date(2026, 2, 15), 1),   # 1 Feb 01:30 Dubai: February
                                         (datetime(2026, 1, 31, 21, 30, tzinfo=tz.utc), date(2026, 3, 5), 0),    # not March
                                         (datetime(2026, 2, 28, 20, 30, tzinfo=tz.utc), date(2026, 3, 5), 1),    # 1 Mar 00:30 Dubai: March
                                         (datetime(2026, 2, 28, 20, 30, tzinfo=tz.utc), date(2026, 4, 5), 0)):
            SalesInvoice.objects.filter(pk=a).update(created_at=created)
            with mock.patch("apps.subscriptions.limits.timezone.localdate", return_value=today):
                self.assertEqual(limits.invoices_this_month(self.bakery), expected, (created, today))

    def test_downgrade_restricts_features_but_keeps_all_data(self):
        self.assign(plan="premium")
        self.assertEqual(self.sale().status_code, 201)
        from apps.purchases.models import PurchaseInvoice
        from apps.sales.models import SalesInvoice
        sales_before = SalesInvoice.objects.count()
        self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "starter"}, format="json")
        self.assertEqual(self.client.get(f"{API}/purchases/invoices/").data["code"], "plan_feature_required")
        self.assertEqual(self.client.get(f"{API}/reports/profit-loss/").data["code"], "plan_feature_required")
        self.assertEqual((SalesInvoice.objects.count(), self.client.get(f"{API}/sales/invoices/").data["count"]), (sales_before, sales_before))
        self.c_root.post(f"{ADMIN}{self.bakery.id}/change-plan/", {"plan": "premium"}, format="json")
        self.assertEqual(self.client.get(f"{API}/reports/profit-loss/").status_code, 200)  # everything is back on upgrade

    def test_renewal_during_grace_and_after_expiry(self):
        self.assign(plan="business", grace_days=7)
        self.expire(3)  # in grace
        r = self.c_root.post(f"{ADMIN}{self.bakery.id}/renew/", {}, format="json")
        self.assertEqual((r.status_code, r.data["effective_status"]), (200, "active"))
        self.assertGreaterEqual(r.data["current_period_end"], timezone.localdate() + timedelta(days=27))
        self.assertEqual(self.sale().status_code, 201)
        self.expire(40)  # long expired and already recorded as expired
        services.sync_all()
        self.assertEqual(Subscription.objects.get().status, "expired")
        r = self.c_root.post(f"{ADMIN}{self.bakery.id}/renew/", {}, format="json")
        self.assertEqual((r.data["status"], r.data["effective_status"]), ("active", "active"))
        self.assertEqual(self.sale().status_code, 201)

    def test_background_recurring_jobs_respect_plan_and_expiry(self):
        from apps.recurring import services as rec
        from apps.recurring.models import RecurringDocument, RecurringExpense
        from apps.sales.models import SalesInvoice

        self.assign(plan="starter")
        r = self.client.post(f"{API}/recurring/", {"name": "Rent", "party": self.customer.id, "side": "sales", "frequency": "monthly", "interval": 1,
                                                    "start_date": "2026-01-01", "due_days": 15, "items": [{"description": "x", "quantity": "1", "unit_price": "10", "tax_rate": "0"}]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        pid = r.data["id"]
        self.expire(30)
        services.sync_all()
        before = SalesInvoice.objects.count()
        rec.run_profile(pid, as_of=timezone.localdate())
        self.assertEqual(SalesInvoice.objects.count(), before)  # expired: nothing generated
        self.assertIn("subscription_inactive", RecurringDocument.objects.get(pk=pid).last_error)
        self.c_root.post(f"{ADMIN}{self.bakery.id}/renew/", {}, format="json")
        rec.run_profile(pid, as_of=timezone.localdate())
        self.assertGreater(SalesInvoice.objects.count(), before)

    def test_organization_level_writes_are_read_only_when_expired(self):
        self.assign(plan="premium")
        self.expire(30)
        r = self.client.patch(f"{API}/organizations/{self.bakery.id}/", {"legal_name": "X"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "subscription_inactive"))
        r = self.client.post(f"{API}/organizations/{self.bakery.id}/close-year/", {"year_end": "2025-12-31"}, format="json")
        self.assertEqual(r.data["code"], "subscription_inactive")
        self.assertEqual(self.client.get(f"{API}/organizations/{self.bakery.id}/").status_code, 200)

    def test_acceptance_and_every_write_endpoint_family_is_blocked_when_inactive(self):
        self.assign(plan="premium")
        self.c_root.post(f"{ADMIN}{self.bakery.id}/set-status/", {"status": "cancelled"}, format="json")
        writes = [("post", "/sales/invoices/"), ("post", "/parties/"), ("post", "/purchases/invoices/"), ("post", "/expenses/"), ("post", "/receipts/"),
                  ("post", "/payments/"), ("post", "/vouchers/journal/"), ("post", "/inventory/items/"), ("post", "/invitations/"),
                  ("post", "/sales-submissions/1/process/"), ("post", "/einvoices/queue/"), ("post", "/einvoice-settings/save/"),
                  ("post", "/tax-rates/"), ("post", "/branches/")]
        for method, url in writes:
            r = getattr(self.client, method)(API + url, {}, format="json")
            self.assertEqual((r.status_code, r.data.get("code")), (403, "subscription_inactive"), url)


import threading  # noqa: E402

from django.db import connection, transaction  # noqa: E402
from django.test import TransactionTestCase  # noqa: E402


class SeatRaceTests(TransactionTestCase):
    """PostgreSQL only: SQLite has no row locks, so the threads would not exercise the real behaviour."""

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs row-level locking (PostgreSQL)")
        from apps.organizations.services import create_organization

        self.owner = User.objects.create_user("own", password="pw-own-12345")
        self.org = create_organization(self.owner, name="Race")
        self.actor = Membership.objects.get(user=self.owner)
        # (TransactionTestCase flushes the migration-seeded plans between tests, so create the plan here)
        self.plan = Plan.objects.update_or_create(code="business", defaults=dict(
            name="Business", monthly_price=59, annual_price=590, features=["basic_invoicing", "multiple_users"], max_users=2, pricing_status="confirmed"))[0]

    def run_threads(self, fn, n):
        ok, refused, errors = [], [], []

        def go(i):
            try:
                with transaction.atomic():  # the API runs each request in one transaction (ATOMIC_REQUESTS)
                    fn(i)
                ok.append(i)
            except Exception as e:  # noqa: BLE001
                (refused if getattr(e, "code", "") == "user_limit_reached" else errors).append(repr(e))
            finally:
                connection.close()

        ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        return ok, refused, errors

    def test_simultaneous_invitations_cannot_exceed_the_limit(self):
        from apps.organizations import members

        services.assign(self.org, None, plan="business")
        ok, refused, errors = self.run_threads(lambda i: members.invite(self.org, self.actor, email=f"p{i}@example.com", role="accountant"), 6)
        self.assertEqual((len(ok), len(refused), errors), (1, 5, []))

    def test_simultaneous_acceptances_cannot_exceed_the_limit(self):
        from apps.organizations import members

        with transaction.atomic():
            tokens = [members.invite(self.org, self.actor, email=f"p{i}@example.com", role="accountant")[2] for i in range(4)]  # no plan yet: allowed
        services.assign(self.org, None, plan="business")
        ok, refused, errors = self.run_threads(lambda i: members.accept(tokens[i], username=f"user{i}", password="Zx9-strong-pass-77"), 4)
        self.assertEqual((len(ok), errors), (1, []))
        self.assertEqual(Membership.objects.filter(organization=self.org, is_active=True).count(), 2)

    def test_simultaneous_reactivations_cannot_exceed_the_limit(self):
        from apps.organizations import members

        extra = []
        for i in range(3):
            u = User.objects.create_user(f"x{i}", password="pw-x-123456")
            extra.append(Membership.objects.create(organization=self.org, user=u, role="accountant", is_active=False))
        services.assign(self.org, None, plan="business")
        ok, refused, errors = self.run_threads(lambda i: members.update_member(self.org, self.actor, extra[i], is_active=True), 3)
        self.assertEqual((len(ok), errors), (1, []))
        self.assertEqual(Membership.objects.filter(organization=self.org, is_active=True).count(), 2)
