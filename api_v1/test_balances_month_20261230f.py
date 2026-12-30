"""Sarah 2026-12-30f CHILD A: server balances + month filter.

Screenshot shapes: Raw & clean 211 vs Maize 205 + Wheat 120; Sales
managers 380 vs Maize 79,075 + Wheat 30; Packs store 158,210 vs
158,150 + 60 with Pending/Total/kg 0; hero 15 vs detail 200.
Month calendar: choosing a month filters dashboard cards/history,
exact month records, no-record month = zero, all roles.
"""
from datetime import date
from decimal import Decimal

from bag_stock.models import (BagPosition, FinishedStoreStock,
                              ProductionTransfer, SalesGoodsHandover,
                              SalesManagerStock)
from commerce.models import MoneyHandover, ReportedSale
from procurement.models import RawMaterialReceipt

from .changes_20261230 import current_month, shift_month
from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


def month_start(key):
    y, m = key.split("-")
    return date(int(y), int(m), 1)


class ScreenshotBalanceTests(Base):
    def seed_screenshot(self):
        # Raw & clean: maize 205 (120 raw + 85 clean), wheat 120
        # (60 + 60) = 325. Bags with cleaners are separate.
        BagPosition.objects.create(material="maize",
                                   location="raw_store", bags=120)
        BagPosition.objects.create(material="wheat",
                                   location="raw_store", bags=60)
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=85)
        BagPosition.objects.create(material="wheat",
                                   location="clean_store", bags=60)
        BagPosition.objects.create(material="maize",
                                   location="cleaning", bags=50)
        BagPosition.objects.create(material="wheat",
                                   location="cleaning", bags=10)
        # Clean maize pending: 5 sent to production, not accepted.
        ProductionTransfer.objects.create(
            date=TODAY, material="maize", bags=5, sent_by=self.raw,
            recipient=self.prod, status="pending", received_bags=0)
        # Sales managers: 350 maize + 30 wheat = 380 packs. A maize
        # sale worth 79,075 in history must never become the split.
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=350)
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="wheat",
                                         pack_size_kg=10, packs=30)
        ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=1,
            unit_price=Decimal("79075"), total=Decimal("79075"),
            recorded_by=self.sm)
        # Packs store: 158,150 maize + 60 wheat = 158,210, with 10
        # maize pending acceptance by the sales manager.
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10,
                                          packs=158150)
        FinishedStoreStock.objects.create(material="wheat",
                                          pack_size_kg=10, packs=60)
        SalesGoodsHandover.objects.create(
            date=TODAY, material="maize", packs=10, pack_size_kg=10,
            sent_by=self.fin, recipient=self.sm, status="pending",
            received_packs=0)

    def md_dashboard(self, suffix=""):
        r = self.get("md1", f"/api/v1/dashboards/md/{suffix}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def test_raw_clean_card_equals_maize_plus_wheat_and_detail(self):
        self.seed_screenshot()
        data = self.md_dashboard()
        card = data["figures"]["cards"]["raw_clean"]
        self.assertEqual(D(card["value"]), Decimal("325"))
        self.assertEqual(D(card["maize"]), Decimal("205"))
        self.assertEqual(D(card["wheat"]), Decimal("120"))
        self.assertEqual(D(card["maize"]) + D(card["wheat"]),
                         D(card["value"]))
        self.assertEqual(D(card["pending"]), Decimal("5"))
        self.assertEqual(D(card["available"]) + D(card["pending"]),
                         D(card["value"]))
        self.assertEqual(D(data["raw_clean_bags"]), Decimal("325"))
        self.assertEqual(D(data["raw_clean_maize"]), Decimal("205"))
        # Detail (custody) groups raw + clean store: same figures.
        custody = self.custody("md1")
        rows = [b for b in custody["balances"]
                if b["key"] in ("raw_store_bags", "clean_store_bags")]
        self.assertEqual(len(rows), 4)
        for mat, expected in (("maize", 205), ("wheat", 120)):
            self.assertEqual(
                sum(D(b["total"]) for b in rows
                    if b["material"] == mat), Decimal(expected))
        self.assertEqual(sum(D(b["total"]) for b in rows),
                         Decimal("325"))
        # With cleaners stays its own figure, not in raw & clean.
        self.assertEqual(
            D(data["figures"]["cards"]["with_cleaners"]["value"]),
            Decimal("60"))

    def test_sales_managers_card_and_detail_not_money_history(self):
        self.seed_screenshot()
        data = self.md_dashboard()
        card = data["figures"]["cards"]["sales_managers"]
        self.assertEqual(D(card["value"]), Decimal("380"))
        self.assertEqual(D(card["maize"]), Decimal("350"))
        self.assertEqual(D(card["wheat"]), Decimal("30"))
        self.assertEqual(D(data["sales_manager_packs"]),
                         Decimal("380"))
        custody = self.custody("md1")
        rows = {b["material"]: b for b in custody["balances"]
                if b["key"] == "packs_in_hand"}
        self.assertEqual(D(rows["maize"]["total"]), Decimal("350"))
        self.assertEqual(D(rows["wheat"]["total"]), Decimal("30"))
        for row in rows.values():
            self.assertBalanceShape(row)
            self.assertEqual(D(row["pack_size_kg"]), Decimal("10"))

    def test_finished_store_pending_total_kg_not_zero(self):
        self.seed_screenshot()
        data = self.md_dashboard()
        card = data["figures"]["cards"]["finished"]
        self.assertEqual(D(card["value"]), Decimal("158210"))
        self.assertEqual(D(card["maize"]), Decimal("158150"))
        self.assertEqual(D(card["wheat"]), Decimal("60"))
        self.assertEqual(D(card["pending"]), Decimal("10"))
        self.assertEqual(D(card["available"]), Decimal("158200"))
        custody = self.custody("md1")
        rows = {b["material"]: b for b in custody["balances"]
                if b["key"] == "finished_store_packs"}
        self.assertEqual(D(rows["maize"]["total"]),
                         Decimal("158150"))
        self.assertEqual(D(rows["maize"]["pending"]), Decimal("10"))
        self.assertEqual(D(rows["maize"]["available"]),
                         Decimal("158140"))
        self.assertEqual(D(rows["wheat"]["total"]), Decimal("60"))
        for row in rows.values():
            self.assertBalanceShape(row)
            self.assertEqual(D(row["pack_size_kg"]), Decimal("10"))
        # Dashboard = detail = custody = stock endpoint.
        r = self.get("md1", "/api/v1/stock/finished/")
        self.assertEqual(r.status_code, 200, r.content)
        section = r.json()["data"]["balances"]["finished_store"]
        self.assertEqual(D(section["total"]), Decimal("158210"))
        self.assertEqual(D(section["pending"]), Decimal("10"))
        self.assertEqual(D(section["available"]), Decimal("158200"))

    def test_every_balance_row_available_plus_pending_equals_total(self):
        """Hero 15 vs detail 200 class: no row may carry a total
        that is not available + pending, for any role."""
        self.seed_screenshot()
        # GM direct sale + SM money pending exercise money rows.
        from sales.models import DirectSalePayment
        DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=2,
            unit_price=Decimal("7500"),
            total_sale_value=Decimal("15000"),
            amount_received_cash=Decimal("15000"),
            buyer_name="Adaeze", recorded_by=self.gm)
        MoneyHandover.objects.create(
            date=TODAY, sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash",
            amount=Decimal("5000"), status="pending")
        for who in ("md1", "gm1", "raw1", "prod1", "fin1", "sm1"):
            custody = self.custody(who)
            self.assertTrue(custody["balances"], who)
            for row in custody["balances"]:
                self.assertBalanceShape(row)


class MonthFilterTests(Base):
    def setUp(self):
        super().setUp()
        self.cur = current_month(TODAY)
        self.prev = shift_month(self.cur, -1)
        self.empty = shift_month(self.cur, -2)
        # Previous month: 100 maize raw received, one maize sale.
        RawMaterialReceipt.objects.create(
            date=month_start(self.prev), material_type="maize",
            supplier="Prev Supplier", num_bags=100,
            received_by=self.raw)
        ReportedSale.objects.create(
            date=month_start(self.prev), material="maize",
            pack_size_kg=10, packs=2, unit_price=Decimal("9000"),
            total=Decimal("18000"), recorded_by=self.sm)
        # Current month: 205 maize + 120 wheat raw, bigger sale.
        RawMaterialReceipt.objects.create(
            date=TODAY, material_type="maize", supplier="Cur Supplier",
            num_bags=205, received_by=self.raw)
        RawMaterialReceipt.objects.create(
            date=TODAY, material_type="wheat", supplier="Cur Supplier",
            num_bags=120, received_by=self.raw)
        ReportedSale.objects.create(
            date=TODAY, material="wheat", pack_size_kg=10, packs=3,
            unit_price=Decimal("10000"), total=Decimal("30000"),
            recorded_by=self.sm)
        # Live custody position (current month cards).
        BagPosition.objects.create(material="maize",
                                   location="raw_store", bags=205)
        BagPosition.objects.create(material="wheat",
                                   location="raw_store", bags=120)

    def test_dashboard_month_cards_differ_and_empty_is_zero(self):
        def cards(suffix):
            r = self.get("md1", f"/api/v1/dashboards/md/{suffix}")
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()["data"]
        cur = cards("")
        self.assertEqual(D(cur["raw_clean_bags"]), Decimal("325"))
        prev = cards(f"?month={self.prev}")
        self.assertEqual(prev["figures"]["month"], self.prev)
        self.assertEqual(prev["figures"]["month_basis"],
                         "month_activity")
        self.assertEqual(D(prev["raw_clean_bags"]), Decimal("100"))
        self.assertEqual(D(prev["raw_clean_maize"]), Decimal("100"))
        self.assertEqual(D(prev["raw_clean_wheat"]), Decimal("0"))
        self.assertEqual(
            D(prev["figures"]["month_sales_total"]),
            Decimal("18000"))
        empty = cards(f"?month={self.empty}")
        self.assertEqual(D(empty["raw_clean_bags"]), Decimal("0"))
        self.assertEqual(D(empty["finished_packs"]), Decimal("0"))
        self.assertEqual(D(empty["sales_manager_packs"]),
                         Decimal("0"))
        self.assertEqual(D(empty["owed_total"]), Decimal("0"))
        self.assertEqual(
            D(empty["figures"]["month_sales_total"]), Decimal("0"))
        for card in empty["figures"]["cards"].values():
            if card.get("value") is not None:
                self.assertEqual(D(card["value"]), Decimal("0"), card)
        # Current month explicitly = live figures.
        explicit = cards(f"?month={self.cur}")
        self.assertEqual(D(explicit["raw_clean_bags"]),
                         Decimal("325"))

    def test_home_custody_stock_money_month(self):
        r = self.get("md1", f"/api/v1/home/?month={self.prev}")
        self.assertEqual(r.status_code, 200, r.content)
        home = r.json()["data"]
        self.assertEqual(D(home["figures"]["raw_clean_bags"]),
                         Decimal("100"))
        rows = [b for b in home["balances"]
                if b["key"] == "raw_store_bags"]
        self.assertEqual(sum(D(b["total"]) for b in rows),
                         Decimal("100"))
        # Custody: balances + history are the month's only.
        r = self.get("raw1", f"/api/v1/custody/me/?month={self.prev}")
        self.assertEqual(r.status_code, 200, r.content)
        custody = r.json()["data"]
        raw_rows = [b for b in custody["balances"]
                    if b["key"] == "raw_store_bags"]
        self.assertEqual(sum(D(b["total"]) for b in raw_rows),
                         Decimal("100"))
        for h in custody["history"]:
            self.assertTrue(
                str(h.get("date") or "").startswith(self.prev), h)
        r = self.get("raw1", f"/api/v1/custody/me/?month={self.empty}")
        custody = r.json()["data"]
        self.assertTrue(all(D(b["total"]) == 0
                            for b in custody["balances"]))
        self.assertEqual(custody["history"], [])
        # Stock + money summary month.
        r = self.get("md1", f"/api/v1/stock/raw-materials/"
                            f"?month={self.prev}")
        self.assertEqual(r.status_code, 200, r.content)
        section = r.json()["data"]["balances"]["raw_store"]
        self.assertEqual(D(section["total"]), Decimal("100"))
        r = self.get("md1", f"/api/v1/money/summary/"
                            f"?month={self.prev}")
        self.assertEqual(r.status_code, 200, r.content)
        figures = r.json()["data"]["figures"]
        self.assertEqual(D(figures["reported_sales"]["total"]),
                         Decimal("18000"))
        r = self.get("md1", f"/api/v1/money/summary/"
                            f"?month={self.empty}")
        figures = r.json()["data"]["figures"]
        self.assertEqual(D(figures["reported_sales"]["total"]),
                         Decimal("0"))
        self.assertEqual(D(figures["owed_total"]), Decimal("0"))

    def test_month_all_roles_dashboard(self):
        paths = {"raw1": "/api/v1/dashboards/raw-store/",
                 "prod1": "/api/v1/dashboards/production/",
                 "fin1": "/api/v1/dashboards/finished-store/",
                 "sm1": "/api/v1/dashboards/sales-manager/",
                 "gm1": "/api/v1/dashboards/general-manager/",
                 "md1": "/api/v1/dashboards/md/"}
        for who, path in paths.items():
            r = self.get(who, f"{path}?month={self.empty}")
            self.assertEqual(r.status_code, 200, (who, r.content))
            figures = r.json()["data"]["figures"]
            self.assertEqual(figures["month_basis"],
                             "month_activity", who)
            for row in figures.get("balances") or []:
                if row.get("total") is not None:
                    self.assertEqual(D(row["total"]), Decimal("0"),
                                     (who, row))
            for stage in figures.get("hero_chain") or []:
                self.assertEqual(D(stage["total"]), Decimal("0"),
                                 (who, stage))

    def test_invalid_month_is_422_not_current_figures(self):
        for who, path in (
                ("md1", "/api/v1/dashboards/md/?month=2026-13"),
                ("md1", "/api/v1/home/?month=banana"),
                ("md1", "/api/v1/custody/me/?month=2026-1"),
                ("md1", "/api/v1/stock/finished/?month=x"),
                ("md1", "/api/v1/money/summary/?month=x"),
                ("md1", "/api/v1/reports/?month=x")):
            r = self.get(who, path)
            self.assertEqual(r.status_code, 422, (path, r.content))

    def test_etag_and_cache_keyed_by_month(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens['md1']}"}
        prev = self.client.get(
            f"/api/v1/dashboards/md/?month={self.prev}", **headers)
        self.assertEqual(prev.status_code, 200, prev.content)
        etag_prev = prev.headers.get("ETag")
        self.assertTrue(etag_prev)
        # Same month + If-None-Match -> 304; other month -> 200.
        again = self.client.get(
            f"/api/v1/dashboards/md/?month={self.prev}",
            HTTP_IF_NONE_MATCH=etag_prev, **headers)
        self.assertEqual(again.status_code, 304)
        other = self.client.get(
            f"/api/v1/dashboards/md/?month={self.empty}",
            HTTP_IF_NONE_MATCH=etag_prev, **headers)
        self.assertEqual(other.status_code, 200)
        self.assertNotEqual(other.headers.get("ETag"), etag_prev)
        # Dashboard response cache key includes the month query.
        from .corrections_20261229d import _cache_key
        class Req:
            path = "/api/v1/dashboards/md/"
            def __init__(self, month):
                self.GET = {"month": month}
        self.assertNotEqual(
            _cache_key(Req(self.prev), self.md, "md", None),
            _cache_key(Req(self.empty), self.md, "md", None))
