"""Sales portal: restricted role, own-only visibility, duplicates, review workflow, protected files, no accounting effect."""
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import get_resolver
from rest_framework.test import APIClient

from apps.core import perms
from apps.core.models import AuditEntry
from apps.ledger.models import JournalLine, JournalTransaction
from apps.organizations.models import Branch, BranchAccess, Membership
from apps.parties.models import Party
from apps.sales.models import SalesInvoice
from apps.submissions.models import InvoiceSubmission

from .base import AccountingTestCase

User = get_user_model()
API = "/api/v1"
URL = f"{API}/sales-submissions/"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 30
PDF = b"%PDF-1.4\n" + b"0" * 30


def upload(data=PNG, name="inv.png"):
    return SimpleUploadedFile(name, data, "image/png")


class SubmissionTests(AccountingTestCase):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.sam, self.c_sam = self.member("sam", "sales")
        self.sue, self.c_sue = self.member("sue", "sales")
        self.acc_m, self.c_acc = self.member("acc", "admin")

    def member(self, name, role, org=None, permissions=None):
        u = User.objects.create_user(name, password="pw-xx-123456")
        m = Membership.objects.create(user=u, organization=org or self.bakery, role=role, permissions=permissions)
        client = self.as_user(u, org or self.bakery)
        return (u, client) if role == "sales" else (m, client)

    def submit(self, client, number="INV-1", data=None, **extra):
        body = {"invoice_number": number, "file": data or upload(), "customer": self.customer.id, "amount": "100.00", **extra}
        response = client.post(URL, body, format="multipart")
        return response

    def made(self, client=None, number="INV-1"):
        r = self.submit(client or self.c_sam, number)
        self.assertEqual(r.status_code, 201, r.content)
        return r.data["id"]

    def review(self, pk, client=None, **body):
        return (client or self.client).post(f"{URL}{pk}/review/", body, format="json")

    def rows(self, r):
        return r.data["results"] if isinstance(r.data, dict) else r.data

    def invoice(self):
        r = self.sale()
        self.assertEqual(r.status_code, 201, r.content)
        return r.data

    # submission ------------------------------------------------------------------------------
    def test_submit_has_no_accounting_effect(self):
        before = (SalesInvoice.objects.count(), JournalTransaction.objects.count(), JournalLine.objects.count())
        r = self.submit(self.c_sam, "  inv  7 ", notes="van 2")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.data["invoice_number"], r.data["status"], r.data["submitted_by_name"]), ("inv 7", "pending", "sam"))
        self.assertNotIn("file", r.data)
        self.assertNotIn("internal_notes", r.data)
        self.assertEqual(before, (SalesInvoice.objects.count(), JournalTransaction.objects.count(), JournalLine.objects.count()))
        self.assertEqual(self.submit(self.c_sam, "P-1", SimpleUploadedFile("a.pdf", PDF)).data["content_type"], "application/pdf")

    def test_file_validation(self):
        for data, code in ((upload(b"MZ not an image", "x.png"), "file_invalid_type"), (upload(b"<svg onload=1>", "x.svg"), "file_invalid_type"),
                           (upload(PNG + b"0" * (10 * 1024 * 1024)), "file_too_large")):
            self.assertEqual(self.submit(self.c_sam, "F", data).data["code"], code)
        self.assertEqual(self.c_sam.post(URL, {"invoice_number": "F"}, format="multipart").data["code"], "file_required")
        self.assertEqual(self.submit(self.c_sam, "   ").data["code"], "invoice_number_required")
        self.assertEqual(InvoiceSubmission.objects.count(), 0)

    def test_duplicates_across_salespeople_until_rejected(self):
        pk = self.made(number="Ab 12")
        for number in ("ab 12", "  AB   12  "):
            self.assertEqual(self.submit(self.c_sue, number).data["code"], "duplicate_invoice_number")
        other = self.member("olga", "sales", org=self.other)[1]
        foreign = Party.objects.create(organization=self.other, name="Foreign Cust", kind="customer")
        self.assertEqual(self.submit(other, "ab 12", customer=foreign.id).status_code, 201)  # another organization is separate
        self.assertEqual(self.review(pk, status="rejected", feedback="blurred").status_code, 200)
        self.assertEqual(self.submit(self.c_sue, "AB 12").status_code, 201)

    # restriction -----------------------------------------------------------------------------
    def test_sales_is_refused_by_every_other_endpoint(self):
        allowed = perms.SALES_VIEWS | {"OrganizationViewSet", "LoginView", "LogoutView", "MeView", "InvitationLookupView",
                                       "InvitationAcceptView", "PasswordResetConfirmView", "PermissionCatalogView", "APIRootView", "RedirectView",
                                       "PlanViewSet", "RegisterView", "PublicPlansView"}  # price list: readable by any signed-in user, writable only by the platform admin
        checked = []

        def walk(patterns, prefix=""):
            for p in patterns:
                route = prefix + str(p.pattern)
                if hasattr(p, "url_patterns"):
                    walk(p.url_patterns, route)
                    continue
                cls = getattr(p.callback, "cls", None) or getattr(p.callback, "view_class", None)
                if cls is None or cls.__name__ in allowed or not route.startswith("api/") or "format" in route:
                    continue
                url = "/" + route.replace("^", "").replace("$", "")
                import re

                url = re.sub(r"\(\?P<[^>]+>[^)]*\)|<[^>]+>", "1", url)
                for method in ("get", "post", "patch", "delete"):
                    r = getattr(self.c_sam, method)(url)
                    checked.append(url)
                    self.assertIn(r.status_code, (403, 405), f"{method} {url} ({cls.__name__}) -> {r.status_code}")

        walk(get_resolver().url_patterns)
        self.assertGreater(len(set(checked)), 60)

    def test_sales_cannot_create_invoices_or_escape(self):
        self.assertEqual(self.sale_as(self.c_sam).status_code, 403)
        for url in ("accounts/", "parties/", "tax-rates/", "branches/", "inventory/items/", "reports/profit-loss/", "accounts/balances/"):
            self.assertEqual(self.c_sam.get(f"{API}/{url}").status_code, 403, url)
        self.assertEqual(self.c_sam.post(f"{API}/organizations/", {"name": "Mine", "base_currency": "AED"}, format="json").status_code, 403)
        org = self.c_sam.get(f"{API}/organizations/").data["results"][0]
        self.assertEqual(set(org), {"id", "name", "role", "base_currency", "books_locked_through", "permissions"})
        self.assertEqual(self.c_sam.get(f"{API}/organizations/{self.bakery.id}/").status_code, 403)
        for path in ("fiscal-years/", "lock-history/"):
            self.assertEqual(self.c_sam.get(f"{API}/organizations/{self.bakery.id}/{path}").status_code, 403)

    def sale_as(self, client):
        return client.post(f"{API}/sales/invoices/", {"party": self.customer.id, "date": "2026-01-10",
                           "items": [{"description": "x", "quantity": "1", "unit_price": "1"}]}, format="json")

    def test_stored_extra_permissions_cannot_widen_the_sales_role(self):
        Membership.objects.filter(user=self.sam).update(permissions=perms.as_lists(perms.PRESETS["admin"]))
        self.assertEqual(self.sale_as(self.c_sam).status_code, 403)
        self.assertEqual(self.c_sam.get(f"{API}/accounts/").status_code, 403)
        pk = self.made()
        self.assertEqual(self.review(pk, client=self.c_sam, status="processed").status_code, 403)
        effective = perms.effective(Membership.objects.get(user=self.sam))
        self.assertEqual({k: v for k, v in effective.items() if v},
                         {"submit_invoices": {"view", "create"}, "sales_submissions": {"view"}})

    def test_own_only_and_no_status_change_edit_or_delete(self):
        pk = self.made()
        self.assertEqual(self.rows(self.c_sue.get(URL)), [])
        for r in (self.c_sue.get(f"{URL}{pk}/"), self.c_sue.get(f"{URL}{pk}/file/")):
            self.assertEqual(r.status_code, 404)
        for status in ("processed", "rejected", "in_review"):
            self.assertEqual(self.review(pk, client=self.c_sam, status=status, feedback="x").status_code, 403)
        self.assertEqual(self.c_sam.get(f"{URL}{pk}/history/").status_code, 403)
        self.assertEqual(self.c_sam.patch(f"{URL}{pk}/", {"notes": "x"}, format="json").status_code, 405)
        self.assertEqual(self.c_sam.delete(f"{URL}{pk}/").status_code, 405)
        self.assertEqual(InvoiceSubmission.objects.get(pk=pk).status, "pending")

    def test_team_view_only_when_granted_and_still_no_review(self):
        pk = self.made()
        Membership.objects.filter(user=self.sue).update(permissions={"submit_invoices": ["view", "create"], "sales_submissions": ["view"]})
        self.assertEqual([x["id"] for x in self.rows(self.c_sue.get(URL))], [pk])
        self.assertEqual(self.rows(self.c_sue.get(URL + "?mine=1")), [])
        self.assertEqual(self.review(pk, client=self.c_sue, status="processed").status_code, 403)

    def test_other_organization_is_invisible(self):
        pk = self.made()
        bob = self.as_user(self.bob, self.other)
        self.assertEqual(self.rows(bob.get(URL)), [])
        for r in (bob.get(f"{URL}{pk}/"), bob.get(f"{URL}{pk}/file/"), self.review(pk, client=bob, status="processed")):
            self.assertEqual(r.status_code, 404)
        stranger = self.as_user(self.sam, self.other)  # header naming an organization the user does not belong to
        self.assertEqual(stranger.get(URL).status_code, 403)

    def test_branch_isolation(self):
        a, b = (Branch.objects.create(organization=self.bakery, name=n) for n in "AB")
        BranchAccess.objects.create(membership=Membership.objects.get(user=self.sam), branch=a)
        rev, c_rev = self.member("rev", "accountant")
        BranchAccess.objects.create(membership=rev, branch=b)
        self.assertEqual([x["name"] for x in self.c_sam.get(URL + "my-branches/").data], ["A"])
        self.assertEqual(self.submit(self.c_sam, "B", branch=b.id).data["code"], "branch_forbidden")
        pk = self.made()
        self.assertEqual(InvoiceSubmission.objects.get(pk=pk).branch_id, a.id)
        self.assertEqual(c_rev.get(f"{URL}{pk}/").status_code, 404)
        BranchAccess.objects.create(membership=rev, branch=a)
        self.assertEqual(self.as_user(rev.user, self.bakery).get(f"{URL}{pk}/").status_code, 200)

    def test_file_is_protected(self):
        pk = self.made()
        self.assertEqual(APIClient().get(f"{URL}{pk}/file/").status_code, 401)
        r = self.c_sam.get(f"{URL}{pk}/file/")
        self.assertEqual((r.status_code, r["Content-Type"], r["X-Content-Type-Options"]), (200, "image/png", "nosniff"))
        self.assertEqual(b"".join(r.streaming_content), PNG)
        name = InvoiceSubmission.objects.get(pk=pk).file.name
        for url in (f"/media/{name}", f"/{name}"):
            self.assertEqual(self.client.get(url).status_code, 404)

    # review ----------------------------------------------------------------------------------
    def test_review_reject_process_link_history_and_notifications(self):
        notes = f"{API}/submission-notifications/"
        pk = self.made()
        self.assertEqual(self.client.get(notes).data["unread"], 1)
        self.assertEqual(self.c_acc.get(notes).data["unread"], 1)
        self.assertEqual(self.c_sue.get(notes).data["unread"], 0)
        self.assertEqual(self.review(pk, status="in_review", internal_notes="check VAT").status_code, 200)
        self.assertEqual(self.review(pk, status="rejected").data["code"], "reason_required")
        inv = self.invoice()
        journals = JournalTransaction.objects.count()
        r = self.review(pk, status="processed", sales_invoice=inv["id"])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.data["status"], r.data["sales_invoice_number"], r.data["processed_by_name"]), ("processed", inv["number"], "alice"))
        self.assertEqual(JournalTransaction.objects.count(), journals)
        self.assertEqual(self.review(pk, status="rejected", feedback="no").data["code"], "invalid_transition")
        mine = self.c_sam.get(f"{URL}{pk}/").data
        for hidden in ("internal_notes", "sales_invoice", "processed_by_name"):
            self.assertNotIn(hidden, mine)
        self.assertEqual(self.c_sam.get(notes).data["unread"], 1)
        self.c_sam.post(f"{notes}mark-read/")
        self.assertEqual(self.c_sam.get(notes).data["unread"], 0)
        history = self.client.get(f"{URL}{pk}/history/").data
        self.assertEqual([h["changes"]["status"] for h in reversed(history)],
                         [[None, "pending"], ["pending", "in_review"], ["in_review", "processed"]])
        self.assertEqual([h["by"] for h in reversed(history)], ["sam", "alice", "alice"])
        self.assertEqual(history[0]["changes"]["sales_invoice"], [None, inv["number"]])

    def test_rejection_reason_reaches_salesperson_and_is_audited(self):
        pk = self.made()
        self.assertEqual(self.review(pk, status="rejected", feedback="Wrong total").status_code, 200)
        self.assertEqual(self.c_sam.get(f"{URL}{pk}/").data["feedback"], "Wrong total")
        self.assertIn("Wrong total", self.c_sam.get(f"{API}/submission-notifications/").data["results"][0]["message"])
        self.assertEqual(AuditEntry.objects.filter(record_type="submissions.invoicesubmission").first().reason, "Wrong total")

    def test_link_rules(self):
        one, two = self.made(), self.made(number="INV-2")
        inv = self.invoice()
        self.assertEqual(self.review(one, sales_invoice=inv["id"]).status_code, 200)
        self.assertEqual(self.review(two, sales_invoice=inv["id"]).data["code"], "invoice_already_linked")
        self.assertEqual(self.review(two, sales_invoice=999999).data["code"], "invalid_invoice")
        self.client.post(f"{API}/sales/invoices/{inv['id']}/void/")
        self.assertEqual(self.review(one, status="processed").status_code, 200)  # the old link stays; status shows it
        self.assertEqual(self.client.get(f"{URL}{one}/").data["sales_invoice_status"], "void")
        _, c_rev = self.member("r2", "accountant", permissions={"sales_submissions": ["view", "edit"]})
        fresh = self.invoice()
        self.assertEqual(self.review(two, client=c_rev, sales_invoice=fresh["id"]).status_code, 403)

    def test_search_filters_and_summary(self):
        one = self.made(number="AA-1")
        self.made(self.c_sue, "BB-2")
        self.review(one, status="rejected", feedback="x")
        ids = lambda q: len(self.rows(self.client.get(URL + q)))
        self.assertEqual((ids(""), ids("?search=aa"), ids("?status=rejected"), ids(f"?submitted_by={self.sue.id}"),
                          ids("?created_at__date__gte=2999-01-01")), (2, 1, 1, 1, 0))
        self.assertEqual(self.client.get(URL + "summary/").data["total"], 2)
        self.assertEqual(self.c_sam.get(URL + "summary/").data, {"total": 1, "pending": 0, "in_review": 0, "processed": 0, "rejected": 1})
        self.assertEqual({p["name"] for p in self.client.get(URL + "reviewer-options/").data["salespeople"]}, {"sam", "sue"})
        self.assertEqual(self.c_sam.get(URL + "reviewer-options/").status_code, 403)

    def test_existing_roles_keep_access_and_custom_users_gain_nothing(self):
        self.made()
        viewer, c_view = self.member("vi", "viewer")
        custom, c_custom = self.member("cu", "accountant", permissions={"sales_invoices": ["view"]})
        self.assertEqual(c_custom.get(URL).status_code, 403)
        self.assertEqual(self.submit(c_custom, "Z").status_code, 403)
        self.assertEqual(self.submit(c_view, "Z").status_code, 403)
        self.assertEqual(c_view.get(f"{API}/accounts/").status_code, 200)

    def test_deactivated_sales_user_loses_access(self):
        self.made()
        Membership.objects.filter(user=self.sam).update(is_active=False)
        self.assertEqual(self.c_sam.get(URL).status_code, 403)
