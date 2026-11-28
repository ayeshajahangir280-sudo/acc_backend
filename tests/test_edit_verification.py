"""Targeted verification of Edit areas not covered by test_edit_correct."""
from django.db.models import Sum

from apps.core.models import AuditEntry
from apps.inventory import costing
from apps.ledger.models import JournalLine, JournalTransaction
from apps.purchases.models import PurchaseInvoice

from .base import D
from .test_edit_correct import API, Base, User
from apps.organizations.models import Membership

P = "purchases/invoices"


class VerifyBase(Base):
    def member(self, name, role="admin", perms=None):
        u = User.objects.create_user(name, password="pw-xx-123456")
        Membership.objects.create(user=u, organization=self.bakery, role=role, permissions=perms)
        return self.as_user(u, self.bakery)

    def rows(self, ids=None):
        qs = JournalLine.objects.filter(organization=self.bakery)
        if ids is not None:
            qs = qs.filter(transaction_id__in=ids)
        return sorted(qs.values_list("id", "transaction_id", "account_id", "debit", "credit", "date"))


class PurchaseReturnTests(VerifyBase):
    def setUp(self):
        super().setUp()
        self.bill = self.make(P, self.doc_body(self.supplier, "100"))
        self.rbody = lambda price: self.doc_body(self.supplier, price, kind="return", original=self.bill["id"], date="2026-01-12")
        self.ret = self.make(P, self.rbody("40"))

    def test_bill_blocked_by_return_and_return_correction(self):
        r = self.correct(P, self.bill["id"], self.doc_body(self.supplier, "90"))
        self.assertEqual(r.data["code"], "has_returns", r.content)
        old_ids = list(JournalTransaction.objects.values_list("id", flat=True))
        before = self.rows(old_ids)
        r = self.correct(P, self.ret["id"], self.rbody("100"))  # full amount: voided 40 no longer counts
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.rows(old_ids), before)  # no pre-existing line changed
        self.assertEqual(self.balance("ACCOUNTS_PAYABLE"), D("0.00"))
        self.assertEqual(self.balance("PURCHASE_RETURNS"), D("-100.00"))
        self.assertEqual(self.balance("TAX_INPUT"), D("0.00"))
        self.assertTrue(self.trial_balance_ok())

    def test_over_return_and_locked_period_roll_back(self):
        before = (self.rows(), PurchaseInvoice.objects.count(), AuditEntry.objects.count())
        r = self.correct(P, self.ret["id"], self.rbody("101"))
        self.assertEqual(r.data["code"], "over_return", r.content)
        self.lock("2026-01-31")
        r = self.correct(P, self.ret["id"], self.rbody("30"))
        self.assertEqual(r.data["code"], "period_locked", r.content)
        self.assertEqual((self.rows(), PurchaseInvoice.objects.count(), AuditEntry.objects.count()), before)
        self.assertEqual(PurchaseInvoice.objects.get(pk=self.ret["id"]).status, "posted")


class CostedPurchaseTests(VerifyBase):
    def test_costed_bill_correction_keeps_stock_equal_to_ledger(self):
        item = self.make("inventory/items", {"sku": "R", "name": "Flour", "kind": "raw_material", "unit": "kg"})
        costing.enable_costing(self.bakery, self.alice, date="2026-01-01", costs={})
        body = lambda q, price: {"party": self.supplier.id, "date": "2026-01-10",
                                 "items": [{"description": "f", "quantity": q, "unit_price": price, "item": item["id"]}]}
        bill = self.make(P, body("10", "5"))
        r = self.correct(P, bill["id"], body("8", "6"))
        self.assertEqual(r.status_code, 201, r.content)
        rec = costing.reconcile(self.bakery)
        self.assertEqual((rec["total_value"], rec["difference"], rec["quantity_mismatches"]), (D("48.00"), D("0.00"), []))
        self.assertEqual(rec["items"][0]["quantity"], D("8"))
        self.assertTrue(self.trial_balance_ok())


class PendingApprovalTests(VerifyBase):
    def setUp(self):
        super().setUp()
        self.bakery.bill_approval_required = self.bakery.expense_approval_required = True
        self.bakery.approval_min_amount = D("0")
        self.bakery.save()

    def test_custom_approver_cannot_approve_own_edit_for_bill_or_expense(self):
        grant = {"purchase_invoices": ["view", "edit", "post"], "expenses": ["view", "edit", "post"]}
        editor, other = self.member("ed", perms=grant), self.member("ap", perms=grant)
        expense = lambda a: {"date": "2026-01-10", "expense_account": self.rent.id, "paid_through": self.cash.id, "amount": a}
        for path, first, second in ((P, self.doc_body(self.supplier, "10"), self.doc_body(self.supplier, "20")),
                                    ("expenses", expense("10"), expense("20"))):
            doc = self.make(path, first)
            self.assertEqual(self.correct(path, doc["id"], second, client=editor, reason="").status_code, 200)
            self.assertEqual(self.journals(), 0 if path == P else 1)
            r = editor.post(f"{API}/{path}/{doc['id']}/approve/", {}, format="json")
            self.assertEqual(r.data.get("code"), "self_approval", r.content)
            r = other.post(f"{API}/{path}/{doc['id']}/approve/", {}, format="json")
            self.assertEqual(r.status_code, 200, r.content)

    def test_edit_without_post_cannot_approve_and_owner_can(self):
        editor = self.member("eo", perms={"purchase_invoices": ["view", "edit"]})
        doc = self.make(P, self.doc_body(self.supplier, "10"))
        self.assertEqual(self.correct(P, doc["id"], self.doc_body(self.supplier, "20"), client=editor).status_code, 200)
        self.assertEqual(editor.post(f"{API}/{P}/{doc['id']}/approve/", {}, format="json").status_code, 403)
        self.assertEqual(self.correct(P, doc["id"], self.doc_body(self.supplier, "30")).status_code, 200)
        self.assertEqual(self.client.post(f"{API}/{P}/{doc['id']}/approve/", {}, format="json").status_code, 200)  # owner


class ExistingAndDelegatedPermissionTests(VerifyBase):
    def test_custom_permission_users_gain_nothing_in_the_four_new_modules(self):
        bill = self.make(P, self.doc_body(self.supplier, "10"))
        # exactly what a custom user could have stored before Edit existed for this module
        old = self.member("cu", perms={"purchase_invoices": ["view", "create", "void"]})
        self.assertEqual(self.correct(P, bill["id"], self.doc_body(self.supplier, "20"), client=old).status_code, 403)

    def test_custom_user_with_previously_stored_edit_can_now_correct(self):
        """Documents behaviour: "edit" stored earlier on sales invoices now includes correct-and-repost."""
        inv = self.make("sales/invoices", self.doc_body(self.customer, "10"))
        c = self.member("cs", perms={"sales_invoices": ["view", "edit"]})
        self.assertEqual(self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "20"), client=c).status_code, 201)

    def test_owner_has_everything_even_with_empty_stored_permissions(self):
        Membership.objects.filter(user=self.alice, organization=self.bakery).update(permissions={})
        bill = self.make(P, self.doc_body(self.supplier, "10"))
        self.assertEqual(self.correct(P, bill["id"], self.doc_body(self.supplier, "20")).status_code, 201)

    def test_delegation_is_limited_to_what_the_delegator_has(self):
        mgr = self.member("mg", perms={"users": ["view", "manage"], "purchase_invoices": ["view"]})
        u = User.objects.create_user("tg", password="pw-xx-123456")
        m = Membership.objects.create(user=u, organization=self.bakery, role="viewer", permissions={})
        r = mgr.patch(f"{API}/members/{m.id}/", {"permissions": {"purchase_invoices": ["view", "edit"]}}, format="json")
        self.assertEqual(r.data.get("code"), "permission_escalation", r.content)


class AuditNameTests(VerifyBase):
    def test_history_shows_account_names_and_stored_data_is_unchanged(self):
        from apps.ledger.models import Account

        office = Account.objects.create(organization=self.bakery, code="6100", name="Office", type="expense")
        body = lambda acc: {"date": "2026-01-10", "expense_account": acc.id, "paid_through": self.cash.id, "amount": "10"}
        e = self.make("expenses", body(self.rent))
        r = self.correct("expenses", e["id"], body(office))
        h = self.client.get(f"{API}/expenses/{r.data['id']}/history/").data[0]
        self.assertEqual(h["changes"]["expense_account"], ["6000 Rent", "6100 Office"])
        self.assertEqual(self.client.get(f"{API}/audit/").data[0]["changes"]["expense_account"], ["6000 Rent", "6100 Office"])
        self.assertEqual(AuditEntry.objects.get().changes["expense_account"], [self.rent.id, office.id])

        inv = self.make("sales/invoices", self.doc_body(self.customer, "10"))
        r = self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "20"))
        h = self.client.get(f"{API}/sales/invoices/{r.data['id']}/history/").data[0]
        self.assertEqual(h["changes"]["items"][1][0]["income_account"], "4000 Sales Revenue")
