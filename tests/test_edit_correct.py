"""Edit: correct-and-repost for posted documents, in-place edit for pending / master records, and the edit trail."""
from django.contrib.auth import get_user_model
from django.db.models import Sum

from apps.core.models import AuditEntry
from apps.ledger.models import Account, JournalLine, JournalTransaction
from apps.organizations.models import Branch, BranchAccess, Membership

from .base import AccountingTestCase, D

User = get_user_model()
API = "/api/v1"
REASON = "wrong amount"


class Base(AccountingTestCase):
    def setUp(self):
        super().setUp()
        self.bank, self.cash = self.acct("BANK"), self.acct("CASH")
        self.rent = Account.objects.create(organization=self.bakery, code="6000", name="Rent", type="expense")

    # helpers ---------------------------------------------------------------------------------
    def net(self, account):
        a = JournalLine.objects.filter(account=account).aggregate(d=Sum("debit"), c=Sum("credit"))
        return (a["d"] or D(0)) - (a["c"] or D(0))

    def lines_of(self, txn_id):
        return sorted(JournalLine.objects.filter(transaction_id=txn_id).values_list("account__code", "debit", "credit", "date"))

    def journals(self):
        return JournalTransaction.objects.filter(organization=self.bakery).count()

    def lock(self, day):
        self.bakery.books_locked_through = day
        self.bakery.save()

    def doc_body(self, party, price, **kw):
        return {"party": party.id, "date": "2026-01-10",
                "items": [{"description": "x", "quantity": "1", "unit_price": price, "tax_rate": "10"}], **kw}

    def make(self, path, body, client=None):
        r = (client or self.client).post(f"{API}/{path}/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.data

    def correct(self, path, pk, body, client=None, reason=REASON):
        return (client or self.client).post(f"{API}/{path}/{pk}/correct/", {**body, "reason": reason}, format="json")

    def assert_reversed_not_rewritten(self, original_journal_id, original_lines):
        """The original entry keeps its lines; it is marked void and has an exact mirror."""
        self.assertEqual(self.lines_of(original_journal_id), original_lines)
        mirror = JournalTransaction.objects.get(reversal_of_id=original_journal_id)
        self.assertEqual(sorted((a, c, d, day) for a, d, c, day in self.lines_of(mirror.id)), original_lines)


class SalesCorrectionTests(Base):
    path = "sales/invoices"

    def setUp(self):
        super().setUp()
        self.inv = self.make(self.path, self.doc_body(self.customer, "100"))
        from apps.sales.models import SalesInvoice

        self.M = SalesInvoice
        self.journal = self.M.objects.get(pk=self.inv["id"]).journal_id
        self.before = self.lines_of(self.journal)

    def test_correct_and_repost_keeps_history(self):
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150"))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertNotEqual(r.data["number"], self.inv["number"])
        self.assertEqual(r.data["replaced"]["number"], self.inv["number"])
        old, new = self.M.objects.get(pk=self.inv["id"]), self.M.objects.get(pk=r.data["id"])
        self.assertEqual((old.status, old.total, new.status, new.total), ("void", D("110.00"), "posted", D("165.00")))
        self.assert_reversed_not_rewritten(self.journal, self.before)
        self.assertEqual(self.balance("ACCOUNTS_RECEIVABLE"), D("165.00"))
        self.assertEqual(self.balance("SALES"), D("-150.00"))
        self.assertEqual(self.balance("TAX_OUTPUT"), D("-15.00"))
        self.assertTrue(self.trial_balance_ok())
        for pk in (old.pk, new.pk):  # the trail is reachable from either side
            h = self.client.get(f"{API}/{self.path}/{pk}/history/").data
            self.assertEqual((h[0]["action"], h[0]["by"], h[0]["reason"], h[0]["record"], h[0]["replacement"]),
                             ("correct", "alice", REASON, old.number, new.number))
            self.assertEqual(h[0]["changes"]["total"], ["110.00", "165.00"])
            self.assertIn("items", h[0]["changes"])

    def test_reason_required_and_kind_fixed(self):
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150"), reason=" ")
        self.assertEqual(r.data["code"], "reason_required")
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150", kind="return"))
        self.assertEqual(r.data["code"], "fixed_field")
        self.assertEqual(self.M.objects.get(pk=self.inv["id"]).status, "posted")

    def test_invalid_replacement_rolls_everything_back(self):
        count, docs = self.journals(), self.M.objects.count()
        bad = self.doc_body(self.customer, "150")
        bad["items"][0]["income_account"] = self.rent.id
        r = self.correct(self.path, self.inv["id"], bad)
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual((self.journals(), self.M.objects.count(), AuditEntry.objects.count()), (count, docs, 0))
        self.assertEqual(self.M.objects.get(pk=self.inv["id"]).status, "posted")
        self.assertEqual(self.lines_of(self.journal), self.before)

    def test_period_lock_protects_both_directions(self):
        self.lock("2026-01-31")
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150", date="2026-02-05"))
        self.assertEqual(r.data["code"], "period_locked", r.content)  # original is in the closed period
        self.lock("2025-12-31")
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150", date="2025-12-15"))
        self.assertEqual(r.data["code"], "period_locked", r.content)  # replacement would land in the closed period
        self.assertEqual(self.M.objects.get(pk=self.inv["id"]).status, "posted")
        self.assertEqual(self.balance("SALES"), D("-100.00"))

    def test_receipt_and_return_block_the_edit(self):
        rc = self.make("receipts", {"party": self.customer.id, "cash_account": self.bank.id, "amount": "50", "date": "2026-01-11",
                                    "allocations": [{"invoice": self.inv["id"], "amount": "50"}]})
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150"))
        self.assertEqual(r.data["code"], "has_allocations", r.content)
        self.assertEqual(self.client.post(f"{API}/receipts/{rc['id']}/void/").status_code, 200)
        self.make(self.path, self.doc_body(self.customer, "10", kind="return", original=self.inv["id"], date="2026-01-12"))
        r = self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "150"))
        self.assertEqual(r.data["code"], "has_returns", r.content)

    def test_correcting_a_return(self):
        body = self.doc_body(self.customer, "40", kind="return", original=self.inv["id"], date="2026-01-12")
        ret = self.make(self.path, body)
        r = self.correct(self.path, ret["id"], {**body, "items": [{"description": "x", "quantity": "1", "unit_price": "100", "tax_rate": "10"}]})
        self.assertEqual(r.status_code, 201, r.content)  # the voided 40 no longer counts against the returnable amount
        self.assertEqual(self.balance("ACCOUNTS_RECEIVABLE"), D("0.00"))
        self.assertEqual(self.balance("SALES_RETURNS"), D("100.00"))

    def test_order_and_billable_documents_are_blocked(self):
        q = self.make("sales/orders", {"kind": "order", **self.doc_body(self.customer, "20")})
        conv = self.client.post(f"{API}/sales/orders/{q['id']}/convert/", {"to": "invoice"}, format="json")
        self.assertEqual(conv.status_code, 201, conv.content)
        r = self.correct(self.path, conv.data["invoice"], self.doc_body(self.customer, "30"))
        self.assertEqual(r.data["code"], "from_order", r.content)

    def test_same_request_twice_posts_once(self):
        body = self.doc_body(self.customer, "150", idempotency_key="fix-1")
        a = self.correct(self.path, self.inv["id"], body)
        count = self.journals()
        b = self.correct(self.path, self.inv["id"], body)
        self.assertEqual((a.status_code, b.status_code, a.data["id"], self.journals()), (201, 200, b.data["id"], count))
        self.assertEqual(self.correct(self.path, self.inv["id"], self.doc_body(self.customer, "1")).data["code"], "not_editable")


class CashAndPurchaseCorrectionTests(Base):
    def test_receipt_allocations_must_be_explicit_and_stay_consistent(self):
        inv = self.make("sales/invoices", self.doc_body(self.customer, "100"))
        base = {"party": self.customer.id, "cash_account": self.bank.id, "date": "2026-01-11"}
        rc = self.make("receipts", {**base, "amount": "50", "allocations": [{"invoice": inv["id"], "amount": "50"}]})
        r = self.correct("receipts", rc["id"], {**base, "amount": "60"})
        self.assertEqual(r.data["code"], "allocations_required", r.content)
        r = self.correct("receipts", rc["id"], {**base, "amount": "500", "allocations": [{"invoice": inv["id"], "amount": "500"}]})
        self.assertEqual(r.data["code"], "over_applied", r.content)  # rolled back: the old allocation is intact
        from apps.treasury.selectors import outstanding_invoices

        outstanding = lambda: outstanding_invoices(self.bakery, "receipt", invoice_ids=[inv["id"]]).get().outstanding
        self.assertEqual(outstanding(), D("60.00"))
        r = self.correct("receipts", rc["id"], {**base, "amount": "70", "allocations": [{"invoice": inv["id"], "amount": "70"}]})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((outstanding(), self.net(self.bank)), (D("40.00"), D("70.00")))
        self.assertTrue(self.trial_balance_ok())

    def test_payment_and_purchase_bill(self):
        bill = self.make("purchases/invoices", self.doc_body(self.supplier, "100"))
        r = self.correct("purchases/invoices", bill["id"], self.doc_body(self.supplier, "80"))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.balance("ACCOUNTS_PAYABLE"), D("-88.00"))
        new = r.data["id"]
        base = {"party": self.supplier.id, "cash_account": self.bank.id, "date": "2026-01-11"}
        pay = self.make("payments", {**base, "amount": "10", "allocations": [{"invoice": new, "amount": "10"}]})
        r = self.correct("purchases/invoices", new, self.doc_body(self.supplier, "90"))
        self.assertEqual(r.data["code"], "has_allocations", r.content)
        r = self.correct("payments", pay["id"], {**base, "amount": "25", "allocations": []})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.balance("ACCOUNTS_PAYABLE"), D("-63.00"))
        self.assertTrue(self.trial_balance_ok())


class ExpenseVoucherTests(Base):
    def expense(self, amount, **kw):
        return {"date": "2026-01-10", "expense_account": self.rent.id, "paid_through": self.cash.id, "amount": amount, **kw}

    def test_posted_expense_correction_and_billed_guard(self):
        e = self.make("expenses", self.expense("100"))
        r = self.correct("expenses", e["id"], self.expense("70", narration="fixed"))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((self.net(self.rent), self.net(self.cash)), (D("70.00"), D("-70.00")))
        h = self.client.get(f"{API}/expenses/{r.data['id']}/history/").data
        self.assertEqual(h[0]["changes"]["total"], ["100.00", "70.00"])

    def test_pending_expense_edits_in_place_and_correction_cannot_unpost(self):
        posted = self.make("expenses", self.expense("100"))
        self.bakery.expense_approval_required, self.bakery.approval_min_amount = True, D("0")
        self.bakery.save()
        r = self.correct("expenses", posted["id"], self.expense("90"))
        self.assertEqual(r.data["code"], "needs_approval", r.content)
        self.assertEqual(self.net(self.rent), D("100.00"))  # original untouched
        pend = self.make("expenses", self.expense("40"))
        count = self.journals()
        r = self.correct("expenses", pend["id"], self.expense("45"), reason="")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.data["id"], r.data["number"], r.data["status"], r.data["replaced"]), (pend["id"], pend["number"], "pending", None))
        self.assertEqual(self.journals(), count)
        h = self.client.get(f"{API}/expenses/{pend['id']}/history/").data
        self.assertEqual((h[0]["action"], h[0]["changes"]["total"]), ("edit", ["40.00", "45.00"]))

    def test_an_admin_cannot_approve_what_they_edited(self):
        self.bakery.bill_approval_required, self.bakery.approval_min_amount = True, D("0")
        self.bakery.save()
        bill = self.make("purchases/invoices", self.doc_body(self.supplier, "100"))
        ad = User.objects.create_user("ad", password="pw-ad-123456")
        Membership.objects.create(user=ad, organization=self.bakery, role="admin")
        c = self.as_user(ad, self.bakery)
        self.assertEqual(self.correct("purchases/invoices", bill["id"], self.doc_body(self.supplier, "120"), client=c).status_code, 200)
        r = c.post(f"{API}/purchases/invoices/{bill['id']}/approve/", {}, format="json")
        self.assertEqual(r.data["code"], "self_approval", r.content)
        self.assertEqual(self.client.post(f"{API}/purchases/invoices/{bill['id']}/approve/", {}, format="json").status_code, 200)
        self.assertEqual(self.balance("ACCOUNTS_PAYABLE"), D("-132.00"))

    def test_voucher_correction(self):
        body = lambda amt: {"type": "journal", "date": "2026-01-10", "lines": [
            {"account": self.rent.id, "debit": amt, "credit": "0"}, {"account": self.cash.id, "debit": "0", "credit": amt}]}
        v = self.make("vouchers", body("25"))
        r = self.correct("vouchers", v["id"], body("35"))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.net(self.rent), D("35.00"))
        r = self.correct("vouchers", r.data["id"], {**body("35"), "type": "general"})
        self.assertEqual(r.data["code"], "fixed_field")
        unbalanced = body("35")
        unbalanced["lines"][1]["credit"] = "1"
        last = self.client.get(f"{API}/vouchers/?status=posted").data["results"][0]["id"]
        self.assertEqual(self.correct("vouchers", last, unbalanced).status_code, 400)
        self.assertEqual(self.net(self.rent), D("35.00"))


class PermissionAndIsolationTests(Base):
    def member(self, name, perms_, role="admin"):
        u = User.objects.create_user(name, password="pw-xx-123456")
        m = Membership.objects.create(user=u, organization=self.bakery, role=role, permissions=perms_)
        return m, self.as_user(u, self.bakery)

    def test_edit_does_not_grant_void_or_post_and_view_does_not_grant_edit(self):
        inv = self.make("sales/invoices", self.doc_body(self.customer, "100"))
        _, viewer = self.member("v1", {"sales_invoices": ["view", "create", "void"]})
        self.assertEqual(self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "1"), client=viewer).status_code, 403)
        _, editor = self.member("e1", {"sales_invoices": ["view", "edit"]})
        self.assertEqual(editor.post(f"{API}/sales/invoices/{inv['id']}/void/").status_code, 403)
        self.assertEqual(editor.post(f"{API}/sales/invoices/", self.doc_body(self.customer, "1"), format="json").status_code, 403)
        r = self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "120"), client=editor)
        self.assertEqual(r.status_code, 201, r.content)

    def test_edit_is_per_module(self):
        inv = self.make("sales/invoices", self.doc_body(self.customer, "100"))
        ret = self.make("sales/invoices", self.doc_body(self.customer, "10", kind="return", original=inv["id"], date="2026-01-12"))
        bill = self.make("purchases/invoices", self.doc_body(self.supplier, "100"))
        _, c = self.member("e2", {"sales_invoices": ["view", "edit"], "sales_returns": ["view"], "purchase_invoices": ["view"]})
        self.assertEqual(self.correct("sales/invoices", ret["id"], self.doc_body(self.customer, "5"), client=c).status_code, 403)
        self.assertEqual(self.correct("purchases/invoices", bill["id"], self.doc_body(self.supplier, "5"), client=c).status_code, 403)

    def test_owner_can_grant_and_revoke(self):
        m, c = self.member("e3", {"contacts": ["view"]})
        url = f"{API}/parties/{self.customer.id}/"
        self.assertEqual(c.patch(url, {"phone": "1"}, format="json").status_code, 403)
        self.client.patch(f"{API}/members/{m.id}/", {"permissions": {"contacts": ["view", "edit"]}}, format="json")
        self.assertEqual(c.patch(url, {"phone": "1"}, format="json").status_code, 200)
        self.client.patch(f"{API}/members/{m.id}/", {"permissions": {"contacts": ["view"]}}, format="json")
        self.assertEqual(c.patch(url, {"phone": "2"}, format="json").status_code, 403)
        self.assertTrue(AuditEntry.objects.filter(record_type="organizations.membership", record_id=m.id).count() >= 2)

    def test_other_organization_and_other_branch_cannot_edit(self):
        a, b = (Branch.objects.create(organization=self.bakery, name=n) for n in ("A", "B"))
        inv = self.make("sales/invoices", self.doc_body(self.customer, "100", branch=a.id))
        bob = self.as_user(self.bob, self.other)
        self.assertEqual(self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "1"), client=bob).status_code, 404)
        self.assertEqual(bob.get(f"{API}/sales/invoices/{inv['id']}/history/").status_code, 404)
        m, c = self.member("acc", None, role="accountant")
        BranchAccess.objects.create(membership=m, branch=b)
        self.assertEqual(self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "1", branch=b.id), client=c).status_code, 404)
        BranchAccess.objects.create(membership=m, branch=a)
        BranchAccess.objects.filter(membership=m, branch=b).delete()
        r = self.correct("sales/invoices", inv["id"], self.doc_body(self.customer, "1", branch=b.id), client=self.as_user(m.user, self.bakery))
        self.assertEqual(r.data["code"], "branch_forbidden", r.content)  # cannot move it to an unreachable branch
        self.assertEqual(c.get(f"{API}/audit/").status_code, 403)


class MasterDataTests(Base):
    def test_in_place_edits_are_logged_with_before_and_after(self):
        r = self.client.patch(f"{API}/parties/{self.customer.id}/", {"phone": "055"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        item = self.make("inventory/items", {"sku": "F1", "name": "Flour", "kind": "raw_material", "unit": "kg"})
        self.client.patch(f"{API}/inventory/items/{item['id']}/", {"name": "Fine flour"}, format="json")
        self.client.patch(f"{API}/accounts/{self.rent.id}/", {"name": "Office rent"}, format="json")
        self.client.patch(f"{API}/organizations/{self.bakery.id}/", {"legal_name": "Bakery LLC"}, format="json")
        log = {e["record_type"]: e for e in self.client.get(f"{API}/audit/").data}
        self.assertEqual(log["parties.party"]["changes"]["phone"], ["", "055"])
        self.assertEqual(log["inventory.item"]["changes"]["name"], ["Flour", "Fine flour"])
        self.assertEqual(log["ledger.account"]["changes"]["name"], ["Rent", "Office rent"])
        self.assertEqual(log["organizations.organization"]["changes"]["legal_name"], ["", "Bakery LLC"])
        self.assertTrue(all(e["by"] == "alice" for e in log.values()))
        self.assertEqual(self.as_user(self.bob, self.other).get(f"{API}/audit/").data, [])

    def test_history_cannot_be_reclassified(self):
        self.make("expenses", {"date": "2026-01-10", "expense_account": self.rent.id, "paid_through": self.cash.id, "amount": "5"})
        r = self.client.patch(f"{API}/accounts/{self.rent.id}/", {"type": "asset"}, format="json")
        self.assertEqual(r.data["code"], "account_has_transactions", r.content)
        self.make("sales/invoices", self.doc_body(self.customer, "100"))
        r = self.client.patch(f"{API}/parties/{self.customer.id}/", {"kind": "supplier"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_order_edit_is_logged(self):
        o = self.make("sales/orders", {"kind": "quote", **self.doc_body(self.customer, "20")})
        r = self.client.patch(f"{API}/sales/orders/{o['id']}/", self.doc_body(self.customer, "30"), format="json")
        self.assertEqual(r.status_code, 200, r.content)
        h = self.client.get(f"{API}/sales/orders/{o['id']}/history/").data
        self.assertEqual(h[0]["changes"]["total"], ["22.00", "33.00"])


class ProductionAndReceiptFileTests(Base):
    def test_production_run_correction_moves_stock_correctly(self):
        from apps.inventory.models import StockMovement

        raw = self.make("inventory/items", {"sku": "R", "name": "Flour", "kind": "raw_material", "unit": "kg"})
        out = self.make("inventory/items", {"sku": "F", "name": "Bread", "kind": "finished_good", "unit": "pcs"})
        r = self.client.post(f"{API}/inventory/adjustments/", {"item": raw["id"], "quantity": "10", "date": "2026-01-01", "type": "opening"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = lambda made, used: {"date": "2026-01-10", "item": out["id"], "quantity": made, "inputs": [{"item": raw["id"], "quantity": used}]}
        run = self.make("inventory/production", body("4", "3"))
        on_hand = lambda i: StockMovement.objects.filter(item_id=i).aggregate(s=Sum("quantity"))["s"]
        bad = self.correct("inventory/production", run["id"], body("4", "999"))
        self.assertEqual(bad.status_code, 400, bad.content)
        self.assertEqual((on_hand(raw["id"]), on_hand(out["id"])), (D(7), D(4)))  # rolled back
        ok = self.correct("inventory/production", run["id"], body("6", "5"))
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual((on_hand(raw["id"]), on_hand(out["id"])), (D(5), D(6)))

    def test_corrected_expense_keeps_receipts_on_both_records(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from apps.expenses.models import Expense

        body = {"date": "2026-01-10", "expense_account": self.rent.id, "paid_through": self.cash.id, "amount": "10"}
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            e = self.make("expenses", body)
            png = SimpleUploadedFile("r.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20, "image/png")
            self.assertEqual(self.client.post(f"{API}/expenses/{e['id']}/receipts/", {"file": png}, format="multipart").status_code, 201)
            r = self.correct("expenses", e["id"], {**body, "amount": "12"})
            self.assertEqual(r.status_code, 201, r.content)
            old, new = (Expense.objects.get(pk=i).attachments.get() for i in (e["id"], r.data["id"]))
            self.assertNotEqual(old.file.name, new.file.name)
            self.assertTrue(old.file.storage.exists(old.file.name) and new.file.storage.exists(new.file.name))
