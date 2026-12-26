"""Invoice number allocation, cancellation, customer list, amounts, invoice creation from a submission, employee onboarding."""
import shutil
import tempfile
import threading
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.ledger.models import JournalLine, JournalTransaction
from apps.organizations.models import Branch, BranchAccess, Invitation, Membership
from apps.organizations.services import create_organization
from apps.parties.models import Party
from apps.sales.models import SalesInvoice
from apps.submissions import allocation
from apps.submissions.models import InvoiceNumberRange, InvoiceNumberUse, InvoiceSubmission

from .base import AccountingTestCase, D

User = get_user_model()
API = "/api/v1"
URL = f"{API}/sales-submissions/"
RANGES = f"{API}/invoice-number-ranges/"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 30


def png():
    return SimpleUploadedFile("inv.png", PNG, "image/png")


class AllocBase(AccountingTestCase):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.sam, self.c_sam = self.person("sam", "sales")
        self.sue, self.c_sue = self.person("sue", "sales")
        _, self.c_admin = self.person("adm", "admin")
        _, self.c_acc = self.person("acc", "accountant")

    def person(self, name, role, org=None):
        u = User.objects.create_user(name, password="pw-xx-123456", email=f"{name}@example.com")
        Membership.objects.create(user=u, organization=org or self.bakery, role=role)
        return u, self.as_user(u, org or self.bakery)

    def alloc(self, user, start, end, client=None):
        return (client or self.client).post(RANGES, {"salesperson": user.id, "start_no": start, "end_no": end}, format="json")

    def submit(self, client, number=None, amount="100.00", customer=None, **extra):
        body = {"file": png(), "customer": customer or self.customer.id, "amount": amount, **extra}
        if number is not None:
            body["invoice_number"] = number
        return client.post(URL, body, format="multipart")

    def portal(self, client):
        return client.get(URL + "portal/").data

    def two_ranges(self):
        self.assertEqual(self.alloc(self.sam, 1551, 1600).status_code, 201)
        self.assertEqual(self.alloc(self.sue, 1601, 1650).status_code, 201)


class AllocationTests(AllocBase):
    def test_admin_allocates_and_sees_ranges(self):
        r = self.alloc(self.sam, 1551, 1600)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.data["start_no"], r.data["end_no"], r.data["next_no"]), (1551, 1600, 1551))
        self.assertEqual(r.data["stats"], {"total": 50, "used": 0, "cancelled": 0, "remaining": 50, "last_used": None, "next": 1551})
        listed = self.client.get(RANGES).data
        self.assertEqual([x["salesperson_name"] for x in listed], ["sam"])
        self.assertEqual(self.c_acc.get(RANGES).status_code, 200)  # accountants may look

    def test_only_owner_or_admin_can_allocate_and_only_to_sales_members(self):
        self.assertEqual(self.alloc(self.sam, 1, 10, client=self.c_acc).status_code, 403)
        self.assertEqual(self.alloc(self.sam, 1, 10, client=self.c_sam).status_code, 403)
        self.assertEqual(self.c_sam.get(RANGES).status_code, 403)
        self.assertEqual(self.alloc(self.sam, 1, 10, client=self.c_admin).status_code, 201)
        acc_user = Membership.objects.get(user__username="acc").user
        self.assertEqual(self.alloc(acc_user, 11, 20).data["code"], "invalid_salesperson")
        foreign, _ = self.person("fran", "sales", org=self.other)
        self.assertEqual(self.alloc(foreign, 21, 30).data["code"], "invalid_salesperson")

    def test_no_overlap_and_no_duplicate_numbers(self):
        self.two_ranges()
        for start, end in ((1600, 1610), (1540, 1551), (1500, 1700), (1620, 1630)):
            r = self.alloc(self.sam, start, end)
            self.assertEqual((r.status_code, r.data["code"]), (400, "range_overlap"), (start, end))
        self.assertEqual(self.alloc(self.sam, 1700, 1750).status_code, 201)  # adjacent is fine
        self.assertEqual(self.alloc(self.sam, 20, 10).data["code"], "invalid_range")
        self.assertEqual(self.alloc(self.sam, 0, 10).data["code"], "invalid_range")
        other_org = self.as_user(self.bob, self.other)
        foreign, _ = self.person("fran", "sales", org=self.other)
        self.assertEqual(self.alloc(foreign, 1551, 1600, client=other_org).status_code, 201)  # another organization is separate

    def test_numbers_typed_before_allocation_block_a_range(self):
        InvoiceSubmission.objects.create(organization=self.bakery, invoice_number="1570", number_key="1570", file="x", file_name="x",
                                         content_type="image/png", size=1, submitted_by=self.sue)
        self.assertEqual(self.alloc(self.sam, 1551, 1600).data["code"], "range_has_used_numbers")
        self.assertEqual(self.alloc(self.sam, 1571, 1600).status_code, 201)

    def test_extend_safely(self):
        self.two_ranges()
        rid = self.client.get(RANGES).data[0]["id"]
        patch = lambda body: self.client.patch(f"{RANGES}{rid}/", body, format="json")
        self.assertEqual(patch({"end_no": 1590}).data["end_no"], 1590)  # shorten the unused tail
        self.assertEqual(patch({"end_no": 1601}).data["code"], "range_overlap")
        self.assertEqual([self.submit(self.c_sam).status_code for _ in range(2)], [201, 201])
        self.assertEqual(patch({"start_no": 1540}).data["code"], "range_in_use")  # start frozen once used
        self.assertEqual(patch({"end_no": 1551}).data["code"], "range_in_use")  # cannot end before the numbers already used
        self.assertEqual(patch({"end_no": 1600}).data["end_no"], 1600)
        self.assertEqual(self.c_sam.patch(f"{RANGES}{rid}/", {"end_no": 1599}, format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"{RANGES}{rid}/").status_code, 405)

    def test_sequential_numbers_are_assigned_on_submit_not_on_view(self):
        self.two_ranges()
        for _ in range(3):
            p = self.portal(self.c_sam)
            self.assertEqual((p["managed"], p["next_number"], p["remaining"]), (True, 1551, 50))  # viewing never advances
        for n in (1551, 1552, 1553):
            r = self.submit(self.c_sam, number=str(n))
            self.assertEqual((r.status_code, r.data["invoice_number"]), (201, str(n)), r.content)
        self.assertEqual(self.portal(self.c_sam)["next_number"], 1554)
        self.assertEqual(self.portal(self.c_sue)["next_number"], 1601)  # the other person is untouched
        # no typed number at all: still assigned
        self.assertEqual(self.submit(self.c_sam).data["invoice_number"], "1554")

    def test_cannot_skip_reuse_or_use_anothers_numbers(self):
        self.two_ranges()
        for bad in ("1553", "1550", "1601", "1651", "1551x", "INV-9"):
            r = self.submit(self.c_sam, number=bad)
            self.assertEqual((r.status_code, r.data["code"]), (400, "number_mismatch"), bad)
        self.assertEqual(self.portal(self.c_sam)["next_number"], 1551)
        self.assertEqual(self.submit(self.c_sam, number="1551").status_code, 201)
        self.assertEqual(self.submit(self.c_sam, number="1551").data["code"], "number_mismatch")  # no reuse
        self.assertEqual(InvoiceNumberUse.objects.filter(number=1551).count(), 1)
        # free-text numbers inside an allocated range are refused for people without a range
        loose, c_loose = self.person("lou", "sales")
        self.assertEqual(self.submit(c_loose, number="1610").data["code"], "number_reserved")
        self.assertEqual(self.submit(c_loose, number="INV-7").status_code, 201)  # no range: the earlier manual behaviour

    def test_range_runs_out(self):
        self.alloc(self.sam, 5, 6)
        self.assertEqual([self.submit(self.c_sam).status_code for _ in range(2)], [201, 201])
        r = self.submit(self.c_sam)
        self.assertEqual((r.status_code, r.data["code"]), (400, "range_exhausted"))
        self.assertEqual(self.portal(self.c_sam)["next_number"], None)
        self.alloc(self.sam, 7, 9)
        self.assertEqual(self.submit(self.c_sam).data["invoice_number"], "7")  # continues in the new range

    def test_failed_submission_does_not_consume_a_number(self):
        self.alloc(self.sam, 100, 110)
        bad_file = SimpleUploadedFile("x.png", b"not an image", "image/png")
        self.assertEqual(self.submit(self.c_sam, file=bad_file).status_code, 400)
        self.assertEqual(self.submit(self.c_sam, amount="0").status_code, 400)
        with mock.patch("apps.submissions.services.notify", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.submit(self.c_sam)
        self.assertEqual(self.portal(self.c_sam)["next_number"], 100)
        self.assertEqual((InvoiceNumberUse.objects.count(), InvoiceSubmission.objects.count()), (0, 0))
        self.assertEqual(self.submit(self.c_sam).data["invoice_number"], "100")

    def test_database_refuses_a_second_claim_of_the_same_number(self):
        self.alloc(self.sam, 100, 110)
        self.assertEqual(self.submit(self.c_sam).status_code, 201)
        rng = InvoiceNumberRange.objects.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            InvoiceNumberUse.objects.create(organization=self.bakery, number_range=rng, number=100, kind="cancelled", used_by=self.sue)


class CancellationTests(AllocBase):
    def setUp(self):
        super().setUp()
        self.two_ranges()

    def cancel(self, reason="Customer cancelled order", client=None):
        return (client or self.c_sam).post(URL + "cancel-number/", {"reason": reason}, format="json")

    def test_cancel_with_reason_advances_and_is_never_reused(self):
        self.assertEqual(self.submit(self.c_sam).data["invoice_number"], "1551")
        r = self.cancel()
        self.assertEqual((r.status_code, r.data["number"]), (201, 1552), r.content)
        p = self.portal(self.c_sam)
        self.assertEqual((p["next_number"], p["used"], p["cancelled_numbers"], p["remaining"]), (1553, 1, 1, 48))
        self.assertEqual(self.submit(self.c_sam, number="1552").data["code"], "number_mismatch")
        self.assertEqual(self.submit(self.c_sam).data["invoice_number"], "1553")
        use = InvoiceNumberUse.objects.get(number=1552)
        self.assertEqual((use.kind, use.reason, use.used_by_id), ("cancelled", "Customer cancelled order", self.sam.id))

    def test_reason_is_mandatory_and_nothing_is_consumed_without_it(self):
        for reason in ("", "   ", "x", None):
            self.assertEqual(self.cancel(reason).data["code"], "reason_required")
        self.assertEqual(self.portal(self.c_sam)["next_number"], 1551)

    def test_only_the_owner_of_the_number_can_cancel_it(self):
        self.cancel()
        self.assertEqual(self.portal(self.c_sue)["next_number"], 1601)
        loose, c_loose = self.person("lou", "sales")
        self.assertEqual(self.cancel(client=c_loose).data["code"], "range_exhausted")  # no range: nothing to cancel
        self.assertEqual(self.cancel(client=self.c_admin).data["code"], "range_exhausted")  # no range of their own to cancel from

    def test_admin_sees_every_number_and_what_happened_to_it(self):
        self.submit(self.c_sam)
        self.cancel("Wrong customer")
        self.submit(self.c_sam)
        rid = self.client.get(RANGES).data[0]["id"]
        rows = self.client.get(f"{RANGES}{rid}/numbers/").data
        self.assertEqual([(r["number"], r["kind"], r["reason"]) for r in rows],
                         [(1551, "submitted", ""), (1552, "cancelled", "Wrong customer"), (1553, "submitted", "")])
        self.assertEqual((rows[0]["status"], rows[0]["customer"], rows[0]["amount"]), ("pending", self.customer.name, "100.00"))
        stats = self.client.get(RANGES).data[0]["stats"]
        self.assertEqual((stats["used"], stats["cancelled"], stats["last_used"], stats["next"], stats["remaining"]), (2, 1, 1553, 1554, 47))
        from apps.core.models import AuditEntry

        self.assertTrue(AuditEntry.objects.filter(record_type="submissions.invoicenumberuse", reason="Wrong customer").exists())

    def test_rejected_number_can_be_resubmitted_once_by_its_owner(self):
        pk = self.submit(self.c_sam).data["id"]
        self.assertEqual(self.submit(self.c_sam, resubmit="1551").data["code"], "number_not_resubmittable")  # not rejected yet
        self.client.post(f"{URL}{pk}/review/", {"status": "rejected", "feedback": "wrong total"}, format="json")
        self.assertEqual(self.portal(self.c_sam)["resubmittable"], [1551])
        self.assertEqual(self.submit(self.c_sue, resubmit="1551").data["code"], "number_not_resubmittable")
        r = self.submit(self.c_sam, resubmit="1551", amount="120.00")
        self.assertEqual((r.status_code, r.data["invoice_number"], r.data["amount"]), (201, "1551", "120.00"), r.content)
        self.assertEqual(self.portal(self.c_sam)["next_number"], 1552)  # the sequence did not move
        self.assertEqual(self.portal(self.c_sam)["resubmittable"], [])
        self.assertEqual(self.submit(self.c_sam, resubmit="1551").data["code"], "number_not_resubmittable")


class CustomerAndAmountTests(AllocBase):
    def setUp(self):
        super().setUp()
        self.alloc(self.sam, 1, 50)

    def test_customer_list_is_minimal_scoped_and_searchable(self):
        Party.objects.create(organization=self.bakery, name="Acme Retail", kind="customer")
        Party.objects.create(organization=self.bakery, name="Both Ltd", kind="both")
        Party.objects.create(organization=self.bakery, name="Gone Co", kind="customer", is_active=False)
        Party.objects.create(organization=self.other, name="Foreign Cust", kind="customer")
        rows = self.c_sam.get(URL + "customers/").data
        self.assertEqual(sorted(r["name"] for r in rows), sorted([self.customer.name, "Acme Retail", "Both Ltd"]))
        self.assertTrue(all(set(r) == {"id", "name"} for r in rows))  # nothing financial or personal
        self.assertEqual([r["name"] for r in self.c_sam.get(URL + "customers/?search=acme").data], ["Acme Retail"])
        for url in ("parties/", f"parties/{self.customer.id}/", f"parties/{self.customer.id}/statement/"):
            self.assertEqual(self.c_sam.get(f"{API}/{url}").status_code, 403, url)
        for method in ("post", "patch", "delete"):
            self.assertEqual(getattr(self.c_sam, method)(f"{API}/parties/{self.customer.id}/").status_code, 403)
        viewer = self.person("vee", "viewer")[1]
        self.assertEqual(viewer.get(URL + "customers/").status_code, 403)

    def test_customer_is_required_and_must_be_a_valid_customer_of_the_organization(self):
        foreign = Party.objects.create(organization=self.other, name="Foreign", kind="customer")
        for customer in (None, "", "abc", foreign.id, self.supplier.id, 99999):
            r = self.c_sam.post(URL, {"file": png(), "amount": "5", **({"customer": customer} if customer is not None else {})}, format="multipart")
            self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_customer"), customer)
        self.assertEqual(self.portal(self.c_sam)["next_number"], 1)

    def test_amount_validation_and_precision(self):
        for bad in (None, "", "abc", "0", "-5", "0.00", "10.005", "1e3x", "NaN", "Infinity", "1000000000000"):
            r = self.submit(self.c_sam, amount=bad) if bad is not None else self.c_sam.post(
                URL, {"file": png(), "customer": self.customer.id}, format="multipart")
            self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_amount"), bad)
        self.assertEqual(self.portal(self.c_sam)["next_number"], 1)
        r = self.submit(self.c_sam, amount="1,250.5")
        self.assertEqual((r.status_code, r.data["amount"], r.data["customer_name"]), (201, "1250.50", self.customer.name))

    def test_submitted_details_cannot_be_changed_by_the_salesperson(self):
        pk = self.submit(self.c_sam).data["id"]
        for body in ({"amount": "1.00"}, {"customer": self.supplier.id}, {"invoice_number": "9"}):
            self.assertEqual(self.c_sam.patch(f"{URL}{pk}/", body, format="json").status_code, 405)
            self.assertEqual(self.c_sam.post(f"{URL}{pk}/review/", body, format="json").status_code, 403)
        sub = InvoiceSubmission.objects.get(pk=pk)
        self.assertEqual((str(sub.amount), sub.customer_id, sub.invoice_number), ("100.00", self.customer.id, "1"))

    def test_amount_and_customer_show_for_both_sides(self):
        pk = self.submit(self.c_sam, amount="75").data["id"]
        mine = self.c_sam.get(f"{URL}{pk}/").data
        theirs = self.client.get(f"{URL}{pk}/").data
        for d in (mine, theirs):
            self.assertEqual((d["amount"], d["customer_name"]), ("75.00", self.customer.name))
        listed = self.client.get(URL + f"?customer={self.customer.id}&search={self.customer.name[:3]}").data["results"]
        self.assertEqual([r["id"] for r in listed], [pk])


class ProcessWithInvoiceTests(AllocBase):
    def setUp(self):
        super().setUp()
        self.alloc(self.sam, 1551, 1600)
        self.sub = self.submit(self.c_sam, amount="105.00").data["id"]

    def invoice(self, client=None, price="100", tax="5", customer=None, **extra):
        body = {"party": customer or self.customer.id, "date": "2026-01-10", "narration": "Manual invoice 1551", "submission": self.sub,
                "items": [{"quantity": "1", "unit_price": price, "tax_rate": tax}], **extra}
        return (client or self.client).post(f"{API}/sales/invoices/", body, format="json")

    def books(self):
        return SalesInvoice.objects.count(), JournalTransaction.objects.count(), JournalLine.objects.count()

    def test_creates_one_posted_invoice_through_the_normal_path_and_links_it(self):
        r = self.invoice()
        self.assertEqual(r.status_code, 201, r.content)
        sub = InvoiceSubmission.objects.get(pk=self.sub)
        self.assertEqual((sub.status, sub.sales_invoice_id, sub.processed_by.username), ("processed", r.data["id"], "alice"))
        inv = SalesInvoice.objects.get(pk=r.data["id"])
        self.assertEqual((inv.status, inv.total, inv.tax_total), ("posted", D("105.00"), D("5.00")))
        self.assertEqual(inv.number, "SI-000001")  # numbering stays the system's
        self.assertEqual(inv.narration, "Manual invoice 1551")
        self.assertEqual(self.balance("ACCOUNTS_RECEIVABLE"), D("105.00"))
        self.assertEqual((self.balance("SALES"), self.balance("TAX_OUTPUT")), (D("-100.00"), D("-5.00")))
        self.assertTrue(self.trial_balance_ok())
        mine = self.c_sam.get(f"{URL}{self.sub}/").data
        self.assertEqual(mine["status"], "processed")
        self.assertNotIn("sales_invoice", mine)
        self.assertEqual(self.client.get(f"{URL}{self.sub}/").data["sales_invoice_number"], "SI-000001")
        from apps.core.models import AuditEntry

        self.assertTrue(AuditEntry.objects.filter(record_type="submissions.invoicesubmission", changes__status=["pending", "processed"]).exists())
        self.assertEqual(self.c_sam.get(f"{API}/submission-notifications/").data["unread"], 1)

    def test_cannot_be_processed_twice_and_creates_no_second_invoice(self):
        self.assertEqual(self.invoice().status_code, 201)
        before = self.books()
        r = self.invoice()
        self.assertEqual((r.status_code, r.data["code"]), (400, "already_processed"))
        self.assertEqual(self.books(), before)

    def test_mismatches_roll_the_invoice_back(self):
        before = self.books()
        r = self.invoice(price="100", tax="0")
        self.assertEqual((r.status_code, r.data["code"]), (400, "amount_mismatch"), r.content)
        other = Party.objects.create(organization=self.bakery, name="Other Cust", kind="customer")
        self.assertEqual(self.invoice(customer=other.id).data["code"], "customer_mismatch")
        self.assertEqual(self.invoice(submission=99999).data["code"], "submission_not_found")
        self.assertEqual(self.books(), before)
        self.assertEqual(InvoiceSubmission.objects.get(pk=self.sub).status, "pending")
        self.assertEqual(self.balance("ACCOUNTS_RECEIVABLE"), D("0"))

    def test_rejected_submission_cannot_become_an_invoice(self):
        self.client.post(f"{URL}{self.sub}/review/", {"status": "rejected", "feedback": "bad"}, format="json")
        before = self.books()
        self.assertEqual(self.invoice().data["code"], "already_processed")
        self.assertEqual(self.books(), before)

    def test_unexpected_failure_while_linking_leaves_nothing_behind(self):
        before = self.books()
        with mock.patch("apps.submissions.services.review", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.invoice()
        self.assertEqual(self.books(), before)
        self.assertEqual(InvoiceSubmission.objects.get(pk=self.sub).status, "pending")
        self.assertEqual(self.invoice().status_code, 201)  # and it still works afterwards

    def test_who_may_do_it(self):
        before = self.books()
        self.assertEqual(self.invoice(client=self.c_sam).status_code, 403)  # the salesperson cannot create invoices at all
        # an accountant who can create invoices but may not review submissions: the invoice is NOT left behind
        limited = User.objects.create_user("lim", password="pw-xx-123456")
        Membership.objects.create(user=limited, organization=self.bakery, role="admin",
                                  permissions={"sales_invoices": ["view", "create"], "sales_submissions": ["view"]})
        r = self.invoice(client=self.as_user(limited, self.bakery))
        self.assertEqual((r.status_code, r.data["code"]), (403, "forbidden"))
        self.assertEqual(self.books(), before)
        self.assertEqual(self.invoice(client=self.c_admin).status_code, 201)  # an admin can

    def test_a_normal_invoice_is_unaffected(self):
        body = {"party": self.customer.id, "date": "2026-01-10", "items": [{"description": "x", "quantity": "1", "unit_price": "10"}]}
        self.assertEqual(self.client.post(f"{API}/sales/invoices/", body, format="json").status_code, 201)
        self.assertEqual(InvoiceSubmission.objects.get(pk=self.sub).status, "pending")

    def test_branch_isolation_of_the_submission(self):
        a, b = (Branch.objects.create(organization=self.bakery, name=n) for n in "AB")
        BranchAccess.objects.create(membership=Membership.objects.get(user=self.sam), branch=a)
        sub = self.submit(self.c_sam).data["id"]
        rev = User.objects.create_user("rev", password="pw-xx-123456")
        m = Membership.objects.create(user=rev, organization=self.bakery, role="accountant")
        BranchAccess.objects.create(membership=m, branch=b)
        body = {"party": self.customer.id, "date": "2026-01-10", "branch": b.id, "submission": sub,
                "items": [{"quantity": "1", "unit_price": "100"}]}
        r = self.as_user(rev, self.bakery).post(f"{API}/sales/invoices/", body, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (400, "submission_not_found"))
        self.assertEqual(InvoiceSubmission.objects.get(pk=sub).status, "pending")


class OnboardingTests(AllocBase):
    INV = f"{API}/invitations/"

    def accept(self, raw, username, password="Sunny-Ledger-2026"):
        return APIClient().post(f"{API}/auth/invitations/accept/", {"token": raw, "username": username, "password": password}, format="json")

    def test_invite_a_salesperson_with_name_and_branch_and_they_set_their_own_password(self):
        branch = Branch.objects.create(organization=self.bakery, name="Dubai")
        r = self.client.post(self.INV, {"email": "new.rep@example.com", "full_name": "  Nora   Khan ", "role": "sales", "branch": branch.id}, format="json")
        self.assertEqual((r.status_code, r.data["kind"]), (201, "invitation"), r.content)
        self.assertEqual((r.data["invitation"]["full_name"], r.data["invitation"]["branch"]), ("Nora Khan", branch.id))
        self.assertTrue(r.data["invite_path"])
        raw = r.data["invite_path"].split("token=", 1)[1]
        lookup = APIClient().post(f"{API}/auth/invitations/lookup/", {"token": raw}, format="json").data
        self.assertEqual((lookup["full_name"], lookup["role"]), ("Nora Khan", "sales"))
        self.assertEqual(self.accept(raw, "nora", "123").data["code"], "weak_password")
        ok = self.accept(raw, "nora")
        self.assertEqual(ok.status_code, 201, ok.content)
        user = User.objects.get(username="nora")
        self.assertEqual((user.get_full_name(), user.email), ("Nora Khan", "new.rep@example.com"))
        self.assertTrue(user.check_password("Sunny-Ledger-2026"))
        self.assertTrue(user.password.startswith(("pbkdf2_", "argon2", "bcrypt", "scrypt")))  # hashed, never plain
        m = Membership.objects.get(user=user, organization=self.bakery)
        self.assertEqual(m.role, "sales")
        self.assertTrue(BranchAccess.objects.filter(membership=m, branch=branch).exists())
        self.assertEqual(self.accept(raw, "nora2").status_code, 400)  # the link works once

    def test_branch_must_belong_to_the_organization_and_resend_works(self):
        foreign = Branch.objects.create(organization=self.other, name="Elsewhere")
        r = self.client.post(self.INV, {"email": "x@example.com", "role": "sales", "branch": foreign.id}, format="json")
        self.assertEqual(r.data["code"], "invalid_branch")
        r = self.client.post(self.INV, {"email": "x@example.com", "role": "sales"}, format="json")
        new = self.client.post(f"{self.INV}{r.data['invitation']['id']}/resend/").data
        self.assertNotEqual(new["invite_path"], r.data["invite_path"])
        self.assertEqual(Invitation.objects.get().role, "sales")

    def issue(self, member_id, client=None):
        return (client or self.client).post(f"{API}/members/{member_id}/password-reset/", {}, format="json")

    def test_admin_issued_password_reset_lets_the_person_choose_a_new_password(self):
        member = Membership.objects.get(user=self.sam)
        r = self.issue(member.id)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("password", str(r.data).lower().replace("reset-password", ""))
        uid, token = r.data["reset_path"].split("#", 1)[1].replace("uid=", "").split("&token=")
        self.assertTrue(Token.objects.get_or_create(user=self.sam)[1])
        confirm = lambda pw: APIClient().post(f"{API}/auth/password-reset/confirm/", {"uid": uid, "token": token, "password": pw}, format="json")
        self.assertEqual(confirm("123").data["code"], "weak_password")
        self.assertEqual(confirm("Fresh-Passw0rd-77").status_code, 200)
        self.sam.refresh_from_db()
        self.assertTrue(self.sam.check_password("Fresh-Passw0rd-77"))
        self.assertFalse(Token.objects.filter(user=self.sam).exists())  # old sessions signed out
        self.assertEqual(confirm("Another-Passw0rd-88").data["code"], "reset_invalid")  # single use
        bad = APIClient().post(f"{API}/auth/password-reset/confirm/", {"uid": uid, "token": "nope", "password": "Fresh-Passw0rd-99"}, format="json")
        self.assertEqual(bad.data["code"], "reset_invalid")

    def test_who_can_issue_a_reset(self):
        sam_m, sue_m = Membership.objects.get(user=self.sam), Membership.objects.get(user=self.sue)
        self.assertEqual(self.issue(sam_m.id, client=self.c_sue).status_code, 403)  # sales cannot
        self.assertEqual(self.issue(sam_m.id, client=self.c_acc).status_code, 403)  # accountants cannot (users: manage)
        owner_m = Membership.objects.get(user=self.alice)
        self.assertEqual(self.issue(owner_m.id, client=self.c_admin).status_code, 403)  # nobody resets an owner's password below them
        self.assertEqual(self.issue(owner_m.id).data["code"], "self_change")
        # someone who also works in another organization can only reset their own password
        Membership.objects.create(user=self.sue, organization=self.other, role="viewer")
        self.assertEqual(self.issue(sue_m.id).data["code"], "shared_account")
        self.assertEqual(self.as_user(self.bob, self.other).post(f"{API}/members/{sue_m.id}/password-reset/").status_code, 404)

    def test_no_endpoint_stores_or_returns_a_password(self):
        r = self.client.get(f"{API}/members/")
        self.assertNotIn("password", str(r.data).lower())


class ConcurrencyTests(TransactionTestCase):
    def test_simultaneous_submissions_receive_consecutive_numbers(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs row-level locking")
        owner = User.objects.create_user("own", password="pw-own-12345")
        org = create_organization(owner, name="Race")
        rep = User.objects.create_user("rep", password="pw-rep-12345")
        Membership.objects.create(user=rep, organization=org, role="sales")
        allocation.create_range(org, Membership.objects.get(user=owner), salesperson_id=rep.id, start=1, end=20)
        got, errors = [], []

        def go():
            try:
                with transaction.atomic():
                    _, use = allocation.claim(org, rep, "submitted")
                    got.append(use.number)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
            finally:
                connection.close()

        threads = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((errors, sorted(got)), ([], list(range(1, 9))))
        self.assertEqual(InvoiceNumberRange.objects.get().next_no, 9)


class AutoProcessTests(AllocBase):
    """Admin clicks Process: the invoice is created, taxed per the configured default rate, posted, linked, with its document."""

    def setUp(self):
        super().setUp()
        from apps.ledger.models import Account

        self.alloc(self.sam, 1551, 1600)
        self.income = Account.objects.filter(organization=self.bakery, type="income", is_active=True).exclude(system_code="SALES_RETURNS").first()

    def configure(self, rate="5", income=True):
        from apps.taxes.models import TaxRate

        if income:
            self.bakery.default_income_account = self.income
            self.bakery.save()
        if rate is not None:
            TaxRate.objects.create(organization=self.bakery, name=f"VAT {rate}", rate=rate, is_default=True)

    def make(self, amount="105.00"):
        r = self.submit(self.c_sam, amount=amount)
        self.assertEqual(r.status_code, 201, r.content)
        return r.data["id"]

    def process(self, pk, client=None):
        return (client or self.client).post(f"{URL}{pk}/process/", {}, format="json")

    def counts(self):
        return SalesInvoice.objects.count(), JournalTransaction.objects.count()

    def test_process_posts_taxed_invoice_links_and_keeps_the_document(self):
        self.configure("5")
        pk = self.make("105.00")
        r = self.process(pk)
        self.assertEqual(r.status_code, 200, r.content)
        inv = SalesInvoice.objects.get(pk=r.data["sales_invoice"])
        self.assertEqual((inv.status, inv.total, inv.tax_total, inv.subtotal), ("posted", D("105.00"), D("5.00"), D("100.00")))
        self.assertEqual((inv.number[:3], r.data["status"], r.data["sales_invoice_number"]), ("SI-", "processed", inv.number))
        self.assertIn("1551", inv.narration)
        self.assertEqual((self.balance("ACCOUNTS_RECEIVABLE"), self.balance("SALES"), self.balance("TAX_OUTPUT")), (D("105.00"), D("-100.00"), D("-5.00")))
        self.assertTrue(self.trial_balance_ok())
        detail = self.client.get(f"{API}/sales/invoices/{inv.id}/").data
        self.assertEqual((detail["source_submission"]["id"], detail["source_submission"]["has_file"]), (pk, True))
        f = self.client.get(f"{API}/sales/invoices/{inv.id}/submission-file/")
        self.assertEqual((f.status_code, b"".join(f.streaming_content)), (200, PNG))
        self.assertEqual(self.process(pk).data["code"], "already_processed")
        self.assertEqual(SalesInvoice.objects.count(), 1)

    def test_zero_rate_default_is_used_when_explicitly_configured(self):
        self.configure("0")
        inv = SalesInvoice.objects.get(pk=self.process(self.make("80.00")).data["sales_invoice"])
        self.assertEqual((inv.total, inv.tax_total), (D("80.00"), D("0.00")))

    def test_missing_ambiguous_or_unsplittable_tax_creates_nothing(self):
        from apps.taxes.models import TaxRate

        self.configure(None)
        pk = self.make("105.00")
        before = self.counts()
        self.assertEqual(self.process(pk).data["code"], "tax_not_configured")
        TaxRate.objects.create(organization=self.bakery, name="A", rate="5", is_default=True)
        TaxRate.objects.create(organization=self.bakery, name="B", rate="10", is_default=True)
        self.assertEqual(self.process(pk).data["code"], "tax_ambiguous")
        TaxRate.objects.filter(name="B").delete()
        TaxRate.objects.filter(name="A").update(rate="20")
        # 0.03 at 20%: no net price reproduces the amount exactly
        bad = self.make("0.03")
        self.assertEqual(self.process(bad).data["code"], "tax_split_failed")
        self.assertEqual(self.counts(), before)
        self.assertEqual(InvoiceSubmission.objects.get(pk=pk).status, "pending")

    def test_missing_income_account_creates_nothing(self):
        self.configure("5", income=False)
        pk = self.make()
        before = self.counts()
        self.assertEqual(self.process(pk).data["code"], "income_account_not_configured")
        self.assertEqual(self.counts(), before)

    def test_permissions_and_rejected(self):
        self.configure("5")
        pk = self.make()
        self.assertEqual(self.process(pk, self.c_sam).status_code, 403)
        self.client.post(f"{URL}{pk}/review/", {"status": "rejected", "feedback": "no"}, format="json")
        self.assertEqual(self.process(pk).data["code"], "already_processed")
        self.assertEqual(SalesInvoice.objects.count(), 0)

    def test_failure_after_posting_rolls_everything_back(self):
        from unittest import mock

        self.configure("5")
        pk = self.make()
        before = self.counts()
        with mock.patch("apps.submissions.services.review", side_effect=RuntimeError("boom")):
            self.client.raise_request_exception = False
            self.assertEqual(self.process(pk).status_code, 500)
        self.assertEqual(self.counts(), before)
        self.assertEqual(InvoiceSubmission.objects.get(pk=pk).status, "pending")
