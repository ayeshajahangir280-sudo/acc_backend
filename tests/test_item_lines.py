"""Raw materials / finished goods: generated IDs, opening stock, and stock quantities from item lines while inventory costing is off."""
from django.db.models import Sum

from apps.inventory.models import Item, StockMovement

from .test_costing import PURCH, SALES, CostBase, D

ITEMS = "/api/v1/inventory/items/"


class ItemMasterTests(CostBase):
    def add(self, **kw):
        return self.client.post(ITEMS, {"name": "Sugar", "kind": "raw_material", "unit": "kg", **kw}, format="json")

    def test_id_is_generated_per_kind_and_skips_codes_in_use(self):
        Item.objects.create(organization=self.bakery, sku="RM-000002", name="Typed", kind="raw_material")
        self.assertEqual(self.ok(self.add())["sku"], "RM-000001")
        self.assertEqual(self.ok(self.add())["sku"], "RM-000003")
        self.assertEqual(self.ok(self.add(kind="finished_good"))["sku"], "FG-000001")

    def test_opening_stock_is_recorded_as_on_the_given_date(self):
        d = self.ok(self.add(opening_quantity="25", opening_date="2026-01-15"))
        self.assertEqual((d["opening_quantity"], d["opening_date"]), ("25.0000", "2026-01-15"))
        r = self.client.patch(f"{ITEMS}{d['id']}/", {"opening_quantity": "5", "opening_date": "2026-01-16"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_opening_stock_needs_a_date_and_can_be_added_later(self):
        self.assertEqual(self.add(opening_quantity="25").status_code, 400)
        self.assertFalse(Item.objects.filter(name="Sugar").exists())
        d = self.ok(self.add())
        self.assertIsNone(d["opening_quantity"])
        r = self.client.patch(f"{ITEMS}{d['id']}/", {"opening_quantity": "5", "opening_date": "2026-01-16"}, format="json")
        self.assertEqual(r.data["opening_quantity"], "5.0000", r.content)

    def test_opening_stock_with_costing_on_needs_a_unit_cost(self):
        self.ok(self.enable())
        self.assertEqual(self.add(opening_quantity="10", opening_date="2026-01-15").status_code, 400)
        self.assertFalse(Item.objects.filter(name="Sugar").exists())
        self.ok(self.add(opening_quantity="10", opening_date="2026-01-15", unit_cost="3"))
        self.assertEqual(self.bal("INVENTORY"), D("30"))


class ItemLinesWithoutCostingTests(CostBase):
    def qty(self, item):
        return StockMovement.objects.filter(item=item).aggregate(s=Sum("quantity"))["s"] or D("0")

    def opening(self, item, quantity):
        r = self.client.patch(f"{ITEMS}{item.id}/", {"opening_quantity": str(quantity), "opening_date": "2026-01-01"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def void(self, url, doc):
        return self.client.post(f"{url}{doc['id']}/void/", {}, format="json")

    def give_back(self, url, original, party, item, quantity, price):
        return self.client.post(url, {"kind": "return", "original": original["id"], "party": party.id, "date": "2026-03-02",
                                      "items": [self.line(item, quantity, price)]}, format="json")

    def test_invoices_move_quantities_but_not_the_accounts_and_void_restores(self):
        self.opening(self.bread, 10)
        bill = self.ok(self.buy(self.flour, 2, 10))
        sale = self.ok(self.sell(self.bread, 3, "50"))
        self.assertEqual((self.qty(self.flour), self.qty(self.bread)), (D("2"), D("7")))
        self.assertEqual(self.bal("PURCHASES"), D("20"))
        self.assertEqual(abs(self.bal("SALES")), D("150"))
        for url, doc in ((SALES, sale), (PURCH, bill)):
            self.assertEqual(self.void(url, doc).status_code, 200)
        self.assertEqual((self.qty(self.flour), self.qty(self.bread)), (D("0"), D("10")))

    def test_selling_more_than_in_stock_is_refused_and_nothing_is_posted(self):
        r = self.sell(self.bread, 3, "50")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(self.bal("SALES"), D("0"))
        self.assertFalse(StockMovement.objects.exists())

    def test_returns_move_quantities_back_and_cannot_exceed_the_original(self):
        self.opening(self.bread, 10)
        sale = self.ok(self.sell(self.bread, 4, "50"))
        self.ok(self.give_back(SALES, sale, self.customer, self.bread, 3, "50"))
        self.assertEqual(self.qty(self.bread), D("9"))
        self.assertEqual(self.give_back(SALES, sale, self.customer, self.bread, 2, "10").status_code, 400)
        self.assertEqual(self.qty(self.bread), D("9"))

    def test_correcting_a_bill_whose_stock_is_already_sold(self):
        bill = self.ok(self.buy(self.bread, 5, 10))
        self.ok(self.sell(self.bread, 4, "50"))

        def correct(quantity):
            return self.client.post(f"{PURCH}{bill['id']}/correct/", {"reason": "Wrong price", "party": bill["party"], "date": bill["date"],
                                    "items": [self.line(self.bread, quantity, "12")]}, format="json")

        self.assertEqual(correct(2).status_code, 400)          # would leave less than nothing
        self.assertEqual(self.qty(self.bread), D("1"))
        r = correct(6)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.qty(self.bread), D("2"))

    def test_lines_without_an_item_still_post(self):
        line = {"description": "Delivery", "quantity": "1", "unit_price": "25", "tax_rate": "0"}
        r = self.client.post(SALES, {"party": self.customer.id, "date": "2026-03-01", "items": [line]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertFalse(StockMovement.objects.exists())

    def test_return_after_enabling_costing_of_an_earlier_sale(self):
        self.opening(self.bread, 10)
        sale = self.ok(self.sell(self.bread, 3, "50", on="2026-01-05"))
        self.ok(self.enable(on="2026-02-01", costs={self.bread.id: "5"}))
        r = self.give_back(SALES, sale, self.customer, self.bread, 1, "50")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.qty(self.bread), D("7"))
        self.assert_reconciled()
