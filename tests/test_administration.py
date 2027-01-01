"""Platform administration: registration, approvals, admin-only creation of organizations / users, administrators, manual payments."""
from datetime import date, timedelta  # noqa: F401

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APIClient

from apps.administration import access
from apps.administration.models import AccountApproval, PlatformAdmin
from apps.organizations.models import Membership, Organization
from apps.subscriptions.models import Plan, Subscription, SubscriptionPayment

from .base import AccountingTestCase

User = get_user_model()
API = "/api/v1"
REG = {"plan": "starter", "billing_period": "monthly", "full_name": "New Baker", "username": "newbaker", "email": "nb@example.com", "password": "very-secret-123", "organization_name": "New Bakery LLC",
       "legal_name": "New Bakery LLC", "legal_entity_type": "LLC", "trade_licence_no": "TL-1001", "licence_authority": "Dubai DED",
       "trn": "100000000000001", "address_line": "Al Quoz 3", "city": "Dubai", "emirate": "Dubai"}


@override_settings(SELF_SERVICE_ACCESS=False)
class Base(AccountingTestCase):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()  # the public auth endpoints are throttled per client; every test starts fresh
        self.main = User.objects.create_superuser("main", "main@example.com", "pw-main-12345")
        self.admin_client = self.client_for(self.main)

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def set_password_from(self, setup, password):
        frag = setup["setup_path"].split("#", 1)[1]
        parts = dict(x.split("=", 1) for x in frag.split("&"))
        r = APIClient().post(f"{API}/auth/password-reset/confirm/", {"uid": parts["uid"], "token": parts["token"], "password": password}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return parts

    def register(self, **kw):
        return APIClient().post(f"{API}/auth/register/", {**REG, **kw}, format="json")

    def register_pending(self, **kw):
        """A registration left over from when an administrator had to approve it (the approval endpoints still handle those)."""
        r = self.register(**kw)
        self.assertEqual(r.status_code, 201, r.content)
        user = User.objects.get(username=kw.get("username", REG["username"]))
        AccountApproval.objects.create(user=user, status="pending")
        Organization.objects.filter(memberships__user=user).update(approval_status="pending")
        from rest_framework.authtoken.models import Token

        Token.objects.filter(user=user).delete()
        return r

    PAID = {"plan": "starter", "payment": {"amount": "29.00", "paid_on": str(date.today()), "method": "Bank transfer", "reference": "TRX-1"}}

    def approve(self, org, **body):
        Plan.objects.update(pricing_status="confirmed")
        return self.admin_client.post(f"{API}/platform/organizations/{org.id}/approve/", body or self.PAID, format="json")

    def login(self, username, password):
        return APIClient().post(f"{API}/auth/login/", {"username": username, "password": password}, format="json")


class RegistrationAndApprovalTests(Base):
    def test_registration_signs_in_at_once_and_needs_no_administrator(self):
        r = self.register()
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.data["token"])
        self.assertEqual(self.login("newbaker", "very-secret-123").status_code, 200)
        org = Organization.objects.get(name="New Bakery LLC")
        self.assertEqual(org.approval_status, "approved")
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {r.data['token']}", HTTP_X_ORGANIZATION_ID=str(org.id))
        self.assertEqual(c.get(f"{API}/auth/me/").status_code, 200)
        self.assertEqual(c.get(f"{API}/sales/invoices/").data["code"], "subscription_required")  # until the package is paid

    def test_a_legacy_pending_account_cannot_sign_in_or_use_the_api(self):
        self.register_pending()
        org = Organization.objects.get(name="New Bakery LLC")
        user = User.objects.get(username="newbaker")
        self.assertEqual((org.approval_status, user.approval.status), ("pending", "pending"))
        r = self.login("newbaker", "very-secret-123")
        self.assertEqual((r.status_code, r.data["code"]), (403, "account_pending"))
        # even holding a token, a pending account is refused
        from rest_framework.authtoken.models import Token

        key = Token.objects.create(user=user).key
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {key}", HTTP_X_ORGANIZATION_ID=str(org.id))
        self.assertEqual(c.get(f"{API}/auth/me/").status_code, 401)
        self.assertEqual(c.get(f"{API}/sales/invoices/").status_code, 401)

    def test_approving_the_organization_opens_it_and_the_applicant(self):
        self.register_pending()
        org = Organization.objects.get(name="New Bakery LLC")
        r = self.approve(org)
        self.assertEqual((r.status_code, r.data["approval_status"]), (200, "approved"), r.content)
        self.assertEqual(self.login("newbaker", "very-secret-123").status_code, 200)
        c = self.as_user(User.objects.get(username="newbaker"), org)
        self.assertEqual(c.get(f"{API}/sales/invoices/").status_code, 200)

    def test_user_approved_but_organization_pending_cannot_use_organization_data(self):
        self.register_pending()
        user, org = User.objects.get(username="newbaker"), Organization.objects.get(name="New Bakery LLC")
        self.admin_client.post(f"{API}/platform/users/{user.id}/approve/", {}, format="json")
        self.assertEqual(self.login("newbaker", "very-secret-123").status_code, 200)
        c = self.as_user(user, org)
        r = c.get(f"{API}/sales/invoices/")
        self.assertEqual((r.status_code, r.data["code"]), (403, "organization_not_approved"))
        me = c.get(f"{API}/auth/me/").data
        self.assertEqual(me["memberships"][0]["approval_status"], "pending")
        self.assertEqual(c.patch(f"{API}/organizations/{org.id}/", {"name": "X"}, format="json").status_code, 403)

    def test_rejection_needs_a_reason_and_blocks_sign_in(self):
        self.register_pending()
        user, org = User.objects.get(username="newbaker"), Organization.objects.get(name="New Bakery LLC")
        self.assertEqual(self.admin_client.post(f"{API}/platform/organizations/{org.id}/reject/", {}, format="json").data["code"], "reason_required")
        self.assertEqual(self.admin_client.post(f"{API}/platform/organizations/{org.id}/reject/", {"reason": "Not a UAE business"}, format="json").status_code, 200)
        self.assertEqual(self.admin_client.post(f"{API}/platform/users/{user.id}/reject/", {"reason": "Not a UAE business"}, format="json").status_code, 200)
        self.assertEqual(self.login("newbaker", "very-secret-123").data["code"], "account_rejected")
        org.refresh_from_db()
        self.assertEqual((org.approval_status, org.approval_note), ("rejected", "Not a UAE business"))

    def test_approval_with_a_proposed_plan_is_refused_and_changes_nothing(self):
        self.register_pending()
        org = Organization.objects.get(name="New Bakery LLC")
        body = {"plan": "business", "payment": {"amount": "59.00", "paid_on": str(date.today()), "reference": "B-1"}}
        r = self.admin_client.post(f"{API}/platform/organizations/{org.id}/approve/", body, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "plan_not_confirmed"))
        org.refresh_from_db()
        self.assertEqual(org.approval_status, "pending")
        self.assertEqual(SubscriptionPayment.objects.count(), 0)
        Plan.objects.update(pricing_status="confirmed")
        r = self.admin_client.post(f"{API}/platform/organizations/{org.id}/approve/", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Subscription.objects.get(organization=org).plan.code, "business")

    def test_existing_organizations_and_users_stay_approved(self):
        self.assertEqual(Organization.objects.get(pk=self.bakery.pk).approval_status, "approved")
        self.assertEqual(access.account_status(self.alice), "approved")
        self.assertEqual(self.login("alice", "pw-alice-123").status_code, 200)
        self.assertEqual(self.client.get(f"{API}/sales/invoices/").status_code, 200)

    def test_duplicate_username_email_and_weak_password_are_refused(self):
        self.assertEqual(self.register().status_code, 201)
        self.assertEqual(self.register(email="other@example.com").data["code"], "username_taken")
        self.assertEqual(self.register(username="x2").data["code"], "email_taken")
        self.assertEqual(self.register(username="x3", email="x3@example.com", password="123").data["code"], "weak_password")


class AdminOnlyCreationTests(Base):
    def test_owners_cannot_create_organizations_or_add_users(self):
        r = self.client.post(f"{API}/organizations/", {"name": "Mine"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "admin_only"))
        r = self.client.post(f"{API}/invitations/", {"email": "p@example.com", "role": "accountant"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "admin_only"))

    def test_platform_endpoints_are_for_administrators_only(self):
        for url in ("organizations/", "users/", "admins/", "overview/", "subscriptions/"):
            self.assertEqual(self.client.get(f"{API}/platform/{url}").status_code, 403, url)
        self.assertEqual(self.client.post(f"{API}/platform/admins/", {"user": "bob"}, format="json").status_code, 403)

    def test_admin_creates_organization_with_a_new_owner_and_adds_a_user(self):
        r = self.admin_client.post(f"{API}/platform/organizations/", {"name": "Cafe LLC", "owner": {
            "username": "cafeowner", "email": "cafe@example.com", "full_name": "Cafe Owner"}}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        org = Organization.objects.get(name="Cafe LLC")
        self.assertEqual((org.approval_status, org.base_currency), ("approved", "AED"))
        self.assertEqual(self.login("cafeowner", "anything-at-all-123").status_code, 400)  # no password exists until the owner sets one
        self.set_password_from(r.data["owner_setup"], "very-secret-123")
        self.assertEqual(self.login("cafeowner", "very-secret-123").status_code, 200)
        r = self.admin_client.post(f"{API}/platform/organizations/{org.id}/members/", {
            "username": "cafestaff", "email": "staff@example.com", "role": "accountant"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("setup_path", r.data["setup"])  # a one-time link, never a password
        self.assertTrue(Membership.objects.filter(organization=org, user__username="cafestaff", role="accountant").exists())
        # an organization owner still cannot see another organization through the admin area
        owner_client = self.client_for(User.objects.get(username="cafeowner"))
        self.assertEqual(owner_client.get(f"{API}/platform/organizations/").status_code, 403)

    def test_seat_limit_applies_to_administrators_adding_users(self):
        Plan.objects.update(pricing_status="confirmed")
        self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/assign/", {"plan": "starter"}, format="json")
        r = self.admin_client.post(f"{API}/platform/organizations/{self.bakery.id}/members/", {
            "username": "extra", "email": "extra@example.com"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "user_limit_reached"))
        self.assertFalse(User.objects.filter(username="extra").exists())  # nothing half-created


class AdministratorTests(Base):
    def test_additional_admin_has_the_same_powers_and_main_admin_is_protected(self):
        r = self.admin_client.post(f"{API}/platform/admins/", {"username": "second", "email": "second@example.com"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        second = User.objects.get(username="second")
        self.assertFalse(second.is_superuser)
        self.assertTrue(access.is_platform_admin(second))
        c2 = self.client_for(second)
        self.register_pending()
        org = Organization.objects.get(name="New Bakery LLC")
        Plan.objects.update(pricing_status="confirmed")
        self.assertEqual(c2.post(f"{API}/platform/organizations/{org.id}/approve/", self.PAID, format="json").status_code, 200)
        self.assertEqual(c2.get(f"{API}/platform/subscriptions/").status_code, 200)
        self.assertEqual(c2.get(f"{API}/auth/me/").data["is_platform_admin"], True)
        # the additional admin can add another admin, but nobody can remove the main admin
        r = c2.delete(f"{API}/platform/admins/{self.main.id}/")
        self.assertEqual((r.status_code, r.data["code"]), (403, "main_admin_protected"))
        self.assertEqual(c2.delete(f"{API}/platform/admins/{second.id}/").data["code"], "self_change")
        self.assertEqual(self.admin_client.delete(f"{API}/platform/admins/{second.id}/").status_code, 204)
        self.assertFalse(access.is_platform_admin(User.objects.get(pk=second.pk)))
        self.assertEqual(self.client_for(User.objects.get(pk=second.pk)).get(f"{API}/platform/organizations/").status_code, 403)

    def test_main_admin_is_the_first_superuser_and_other_superusers_are_not_removable_here(self):
        other = User.objects.create_superuser("other", "other@example.com", "pw-other-12345")
        self.assertEqual(access.main_admin().pk, self.main.pk)
        rows = {r["username"]: r for r in self.admin_client.get(f"{API}/platform/admins/").data}
        self.assertEqual((rows["main"]["is_main"], rows["main"]["removable"], rows["other"]["removable"]), (True, False, False))
        self.assertEqual(self.admin_client.delete(f"{API}/platform/admins/{other.id}/").data["code"], "superuser_protected")

    def test_an_administrator_cannot_be_rejected_as_a_user(self):
        PlatformAdmin.objects.create(user=self.bob)
        r = self.admin_client.post(f"{API}/platform/users/{self.bob.id}/reject/", {"reason": "no longer needed"}, format="json")
        self.assertEqual(r.data["code"], "admin_protected")


class PaymentAndPlanTests(Base):
    def setUp(self):
        super().setUp()
        Plan.objects.update(pricing_status="confirmed")
        self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/assign/", {"plan": "starter"}, format="json")

    def pay(self, **kw):
        body = {"amount": "29.00", "paid_on": str(date.today()), "method": "Bank transfer", "reference": "TRX-1", **kw}
        return self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/record-payment/", body, format="json")

    def test_manual_payment_extends_validity_and_is_listed(self):
        Subscription.objects.update(current_period_end=date.today() - timedelta(days=20))
        r = self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/record-payment/",
                                   {"amount": "29.00", "paid_on": str(date.today()), "method": "Bank transfer", "reference": "TRX-1"}, format="json")
        self.assertEqual((r.status_code, r.data["effective_status"]), (201, "active"), r.content)
        p = SubscriptionPayment.objects.get()
        self.assertEqual((str(p.amount), p.reference, p.recorded_by_id), ("29.00", "TRX-1", self.main.id))
        self.assertGreater(p.period_end, date.today())
        rows = self.admin_client.get(f"{API}/platform/subscriptions/{self.bakery.id}/payments/").data
        self.assertEqual([x["reference"] for x in rows], ["TRX-1"])
        self.assertEqual(self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/record-payment/", {"amount": "0", "paid_on": str(date.today())},
                                                format="json").data["code"], "invalid_payment")

    def test_owner_cannot_record_a_payment(self):
        r = self.client.post(f"{API}/platform/subscriptions/{self.bakery.id}/record-payment/", {"amount": "29", "paid_on": str(date.today())}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(SubscriptionPayment.objects.count(), 0)

    def test_higher_plans_include_the_lower_plans_features_and_only_premium_is_multi_user(self):
        s, b, p = (set(Plan.objects.get(code=c).features) for c in ("starter", "business", "premium"))
        self.assertTrue(s < b < p)
        self.assertEqual(sorted(x.code for x in Plan.objects.all() if "multiple_users" in x.features), ["premium"])
        self.assertEqual([(x.name, str(x.monthly_price)) for x in Plan.objects.all()], [("Starter", "29.00"), ("Business", "59.00"), ("Premium", "99.00"), ("E-Invoicing", "89.00")])


class RegistrationPlanTests(Base):
    def test_public_price_list_shows_exact_plans_to_anyone(self):
        r = APIClient().get(f"{API}/public/plans/")
        self.assertEqual(r.status_code, 200)
        rows = {p["code"]: p for p in r.data}
        self.assertEqual([(p["name"], p["monthly_price"], p["annual_price"]) for p in r.data],
                         [("Starter", "29.00", "290.00"), ("Business", "59.00", "590.00"), ("Premium", "99.00", "990.00"), ("E-Invoicing", "89.00", "890.00")])
        labels = {c: {f["label"] for f in p["features"]} for c, p in rows.items()}
        self.assertTrue(labels["starter"] < labels["business"] < labels["premium"])
        self.assertIn("Multiple users", labels["premium"] - labels["business"])
        self.assertNotIn("max_users", r.data[0])  # no internal limits are published

    def test_registration_needs_a_plan_and_remembers_it_for_the_administrator(self):
        self.assertEqual(self.register(plan="").data["code"], "plan_required")
        self.assertEqual(self.register(plan="gold").data["code"], "plan_not_found")
        self.assertEqual(self.register(billing_period="weekly").data["code"], "invalid_period")
        self.assertEqual(self.register_pending(plan="premium", billing_period="annual").status_code, 201)
        row = next(o for o in self.admin_client.get(f"{API}/platform/organizations/?status=pending").data if o["name"] == "New Bakery LLC")
        self.assertEqual((row["requested_plan_name"], row["requested_plan_price"], row["requested_billing_period"], row["self_registered"]),
                         ("Premium", "990.00", "annual", True))
        self.assertTrue(row["activation_pending"])


class ActivationGateTests(Base):
    def setUp(self):
        super().setUp()
        Plan.objects.update(pricing_status="confirmed")
        self.register_pending()
        self.org = Organization.objects.get(name="New Bakery LLC")
        self.owner = User.objects.get(username="newbaker")

    def approve_body(self, **extra):
        return self.admin_client.post(f"{API}/platform/organizations/{self.org.id}/approve/", extra, format="json")

    def test_registered_organization_cannot_be_approved_without_payment_or_authorised_trial(self):
        r = self.approve_body()
        self.assertEqual((r.status_code, r.data["code"]), (400, "payment_or_trial_required"))
        r = self.approve_body(payment={"amount": "29", "paid_on": str(date.today())}, trial_days=14, note="demo")
        self.assertEqual(r.data["code"], "payment_or_trial_required")  # one or the other
        self.assertEqual(self.approve_body(trial_days=14).data["code"], "trial_reason_required")
        self.assertEqual(self.approve_body(trial_days=0, note="x" * 5).data["code"], "payment_or_trial_required")
        self.assertEqual(self.approve_body(trial_days=999, note="long trial").data["code"], "invalid_trial")
        self.org.refresh_from_db()
        self.assertEqual((self.org.approval_status, Subscription.objects.count(), SubscriptionPayment.objects.count()), ("pending", 0, 0))

    def test_payment_activates_with_the_requested_plan_and_three_facts_stay_separate(self):
        r = self.approve_body(payment={"amount": "29.00", "paid_on": str(date.today()), "method": "Bank transfer", "reference": "TRX-9"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.data
        self.assertEqual(d["approval_status"], "approved")  # approval
        self.assertEqual((d["subscription"]["plan"], d["subscription"]["status"], d["subscription"]["is_trial"]), ("Starter", "active", False))  # validity
        self.assertEqual((d["last_payment"]["amount"], d["last_payment"]["reference"]), ("29.00", "TRX-9"))  # payment
        c = self.as_user(self.owner, self.org)
        self.assertEqual(c.get(f"{API}/sales/invoices/").status_code, 200)
        self.assertEqual(c.get(f"{API}/reports/profit-loss/").status_code, 403)  # Starter: no full accounting
        self.assertEqual(c.get(f"{API}/subscription/").data["payments"][0]["reference"], "TRX-9")

    def test_authorised_trial_is_marked_ends_and_is_replaced_by_a_payment(self):
        r = self.approve_body(trial_days=7, note="Demo agreed with the sales team")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.data["subscription"]["is_trial"], r.data["last_payment"]), (True, None))
        sub = Subscription.objects.get()
        self.assertEqual(sub.current_period_end, date.today() + timedelta(days=6))
        self.assertIn("Demo agreed", sub.notes)
        c = self.as_user(self.owner, self.org)
        self.assertEqual(c.get(f"{API}/subscription/").data["is_trial"], True)
        Subscription.objects.update(current_period_end=date.today() - timedelta(days=30))  # trial over
        self.assertEqual(c.post(f"{API}/sales/invoices/", {}, format="json").data["code"], "subscription_inactive")
        r = self.admin_client.post(f"{API}/platform/subscriptions/{self.org.id}/record-payment/",
                                   {"amount": "29.00", "paid_on": str(date.today()), "reference": "AFTER-TRIAL"}, format="json")
        self.assertEqual((r.status_code, r.data["is_trial"], r.data["effective_status"]), (201, False, "active"))

    def test_registered_organization_without_a_subscription_is_never_unrestricted(self):
        Organization.objects.filter(pk=self.org.pk).update(approval_status="approved")  # approved by some other route
        AccountApproval.objects.filter(user=self.owner).update(status="approved")
        c = self.as_user(self.owner, self.org)
        r = c.get(f"{API}/sales/invoices/")
        self.assertEqual((r.status_code, r.data["code"]), (403, "subscription_required"))
        self.assertEqual(c.patch(f"{API}/organizations/{self.org.id}/", {"name": "Z"}, format="json").status_code, 403)
        self.assertTrue(c.get(f"{API}/organizations/").data["results"][0]["activation_pending"])

    def test_existing_and_admin_created_organizations_keep_full_access_without_a_plan(self):
        self.assertFalse(Organization.objects.get(pk=self.bakery.pk).self_registered)
        self.assertEqual(self.client.get(f"{API}/reports/profit-loss/").status_code, 200)
        self.assertEqual(self.client.get(f"{API}/subscription/").data["subscribed"], False)
        r = self.admin_client.post(f"{API}/platform/organizations/", {"name": "Direct Co", "owner": {"email": "d@example.com"}}, format="json")
        self.assertEqual((r.status_code, r.data["activation_pending"]), (201, False))


class PaymentSafetyTests(Base):
    def setUp(self):
        super().setUp()
        Plan.objects.update(pricing_status="confirmed")
        self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/assign/", {"plan": "starter"}, format="json")

    def pay(self, **kw):
        body = {"amount": "29.00", "paid_on": str(date.today()), "method": "Bank transfer", "reference": "TRX-1", **kw}
        return self.admin_client.post(f"{API}/platform/subscriptions/{self.bakery.id}/record-payment/", body, format="json")

    def test_duplicate_reference_is_refused_and_changes_nothing(self):
        self.assertEqual(self.pay().status_code, 201)
        end = Subscription.objects.get().current_period_end
        r = self.pay(reference="trx-1")  # same reference, any case
        self.assertEqual((r.status_code, r.data["code"]), (400, "duplicate_payment"))
        self.assertEqual((SubscriptionPayment.objects.count(), Subscription.objects.get().current_period_end), (1, end))

    def test_same_amount_date_and_method_without_reference_is_a_duplicate(self):
        self.assertEqual(self.pay(reference="").status_code, 201)
        self.assertEqual(self.pay(reference="").data["code"], "duplicate_payment")
        self.assertEqual(self.pay(reference="", method="Cash").status_code, 201)  # a different method is a different payment

    def test_each_payment_extends_from_the_end_of_the_paid_period_and_history_is_complete(self):
        first_end = Subscription.objects.get().current_period_end
        self.pay(reference="A")
        second = Subscription.objects.get().current_period_end
        self.assertGreater(second, first_end)
        self.pay(reference="B")
        self.assertGreater(Subscription.objects.get().current_period_end, second)
        rows = self.admin_client.get(f"{API}/platform/subscriptions/{self.bakery.id}/payments/").data
        self.assertEqual([r["reference"] for r in rows], ["B", "A"][::-1] if rows[0]["paid_on"] < rows[1]["paid_on"] else ["B", "A"])
        self.assertEqual(rows[0]["recorded_by"], "main")

    def test_expired_subscription_restarts_from_today_not_from_the_old_end(self):
        Subscription.objects.update(current_period_end=date.today() - timedelta(days=90))
        self.pay()
        self.assertEqual(Subscription.objects.get().current_period_start, date.today())

    def test_invalid_payments_are_refused(self):
        for bad in ({"amount": "-5"}, {"amount": "abc"}, {"paid_on": "yesterday"}):
            self.assertEqual(self.pay(reference=f"X{bad}", **bad).data["code"], "invalid_payment")
        self.assertEqual(SubscriptionPayment.objects.count(), 0)


class AdminSecurityAndAuditTests(Base):
    def test_every_platform_route_refuses_anonymous_and_non_admin_users(self):
        urls = ["platform/organizations/", "platform/users/", "platform/admins/", "platform/overview/", "platform/audit/", "platform/subscriptions/",
                f"platform/organizations/{self.bakery.id}/approve/", f"platform/organizations/{self.bakery.id}/members/", f"platform/users/{self.bob.id}/approve/",
                f"platform/users/{self.bob.id}/setup-link/", f"platform/admins/{self.bob.id}/", f"platform/subscriptions/{self.bakery.id}/record-payment/",
                f"platform/subscriptions/{self.bakery.id}/assign/", f"platform/subscriptions/{self.bakery.id}/set-status/"]
        for u in urls:
            for method in ("get", "post", "delete"):
                anon = getattr(APIClient(), method)(f"{API}/{u}")
                self.assertEqual(anon.status_code, 401, (method, u))
                owner = getattr(self.client, method)(f"{API}/{u}")
                self.assertIn(owner.status_code, (403, 405), (method, u, owner.status_code))
        self.assertEqual(self.client.post(f"{API}/plans/", {"code": "x"}, format="json").status_code, 403)

    def test_deactivated_administrator_loses_every_power(self):
        PlatformAdmin.objects.create(user=self.bob)
        c = self.client_for(self.bob)
        self.assertEqual(c.get(f"{API}/platform/organizations/").status_code, 200)
        User.objects.filter(pk=self.bob.pk).update(is_active=False)
        self.assertEqual(self.client_for(User.objects.get(pk=self.bob.pk)).get(f"{API}/platform/organizations/").status_code, 403)

    def test_additional_admin_cannot_touch_the_main_administrator(self):
        PlatformAdmin.objects.create(user=self.bob)
        c = self.client_for(self.bob)
        self.assertEqual(c.delete(f"{API}/platform/admins/{self.main.id}/").data["code"], "main_admin_protected")
        self.assertEqual(c.post(f"{API}/platform/users/{self.main.id}/reject/", {"reason": "because"}, format="json").data["code"], "admin_protected")
        self.assertEqual(c.post(f"{API}/platform/users/{self.main.id}/setup-link/").data["code"], "admin_protected")
        self.assertTrue(User.objects.get(pk=self.main.pk).is_superuser)

    def test_sensitive_actions_are_audited_with_actor_and_without_secrets(self):
        Plan.objects.update(pricing_status="confirmed")
        r = self.admin_client.post(f"{API}/platform/organizations/", {"name": "Audit Co", "owner": {"email": "aud@example.com"}, "plan": "starter"}, format="json")
        org_id = r.data["id"]
        setup_url = r.data["owner_setup"]["setup_path"]
        self.admin_client.post(f"{API}/platform/subscriptions/{org_id}/record-payment/", {"amount": "29", "paid_on": str(date.today()), "reference": "AUD-1"}, format="json")
        self.admin_client.post(f"{API}/platform/subscriptions/{org_id}/set-status/", {"status": "suspended", "note": "chargeback"}, format="json")
        self.admin_client.patch(f"{API}/plans/{Plan.objects.get(code='starter').id}/", {"monthly_price": "30.00"}, format="json")
        self.admin_client.post(f"{API}/platform/admins/", {"email": "adm2@example.com"}, format="json")
        self.register_pending()
        reg = Organization.objects.get(name="New Bakery LLC")
        self.admin_client.post(f"{API}/platform/organizations/{reg.id}/reject/", {"reason": "not eligible"}, format="json")
        log = {e["action"]: e for e in self.admin_client.get(f"{API}/platform/audit/").data}
        for a in ("organization_created", "payment_recorded", "subscription_status_changed", "plan_updated", "admin_added", "organization_rejected"):
            self.assertIn(a, log)
            self.assertEqual(log[a]["actor"], "main")
        self.assertEqual(log["payment_recorded"]["detail"]["reference"], "AUD-1")
        self.assertIn("29.00 -> 30.00", log["plan_updated"]["detail"]["monthly_price"])
        everything = str(list(log.values()))
        self.assertNotIn(setup_url.split("token=")[1], everything)  # links and tokens are never logged
        self.assertNotIn("password", everything.lower())
        self.assertEqual(self.client.get(f"{API}/platform/audit/").status_code, 403)

    def test_approval_payment_and_user_creation_are_audited(self):
        Plan.objects.update(pricing_status="confirmed")
        self.register_pending()
        org = Organization.objects.get(name="New Bakery LLC")
        self.approve(org)
        self.admin_client.post(f"{API}/platform/users/", {"email": "u@example.com", "full_name": "U Ser"}, format="json")
        actions = [e["action"] for e in self.admin_client.get(f"{API}/platform/audit/").data]
        self.assertIn("organization_approved", actions)
        self.assertIn("user_created", actions)


class ProductionConfigurationTests(Base):
    """These run with SELF_SERVICE_ACCESS=False, the value the product ships with, and check what owners CAN still do."""

    def test_shipped_default_is_admin_only(self):
        import importlib

        import config.settings as cfg

        self.assertIs(importlib.import_module("config.settings").SELF_SERVICE_ACCESS, False)
        self.assertIs(cfg.SELF_SERVICE_ACCESS, False)
        from django.conf import settings

        self.assertIs(settings.SELF_SERVICE_ACCESS, False)  # this test class runs under the production value

    def test_owner_keeps_member_management_but_cannot_add_people_or_organizations(self):
        # a member added by an administrator
        r = self.admin_client.post(f"{API}/platform/organizations/{self.bakery.id}/members/", {"email": "staff@example.com", "role": "accountant"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        m = Membership.objects.get(organization=self.bakery, user__email="staff@example.com")
        r = self.client.patch(f"{API}/members/{m.id}/", {"role": "viewer"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.client.patch(f"{API}/members/{m.id}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.client.post(f"{API}/invitations/", {"email": "x@example.com", "role": "viewer"}, format="json").data["code"], "admin_only")
        self.assertEqual(self.client.post(f"{API}/organizations/", {"name": "Another"}, format="json").data["code"], "admin_only")
        self.assertEqual(self.client.get(f"{API}/members/").status_code, 200)

    def test_open_invitation_can_still_be_cancelled_and_organization_settings_still_work(self):
        from apps.organizations import members

        m = Membership.objects.get(user=self.alice, organization=self.bakery)
        _, inv, _ = members.invite(self.bakery, m, email="old@example.com", role="viewer")  # an invitation issued before the rule
        self.assertEqual(self.client.post(f"{API}/invitations/{inv.id}/cancel/").status_code, 200)
        self.assertEqual(self.client.patch(f"{API}/organizations/{self.bakery.id}/", {"legal_name": "Bakery LLC"}, format="json").status_code, 200)
