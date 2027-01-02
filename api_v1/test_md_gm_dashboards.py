"""MD/GM money dashboards, milling tiers, cleaning transitions,
staff inventories (owner instructions 2026-12-25)."""
import json
from datetime import date
from decimal import Decimal

from django.test import TestCase

from bag_stock.models import (BagPosition, CleaningJob, ProductionHolding,
                              SalesManagerStock)
from commerce.models import MoneyHandover, MoneyHandoverReceipt
from pricing.models import CommissionConfig, PriceConfig

from .test_custody_batch import PW, make_user


class MdGmDashboardTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.sm = make_user("sm1", "sales_manager")
        self.sm2 = make_user("sm2", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "sm1", "sm2")}
        for channel, mat, price in (
                ("sales_manager", "maize", "9000"),
                ("sales_manager", "wheat", "10000"),
                ("company", "maize", "7500"),
                ("company", "wheat", "8000")):
            PriceConfig.objects.create(
                channel=channel, material_type=mat, product_size="10kg",
                price_per_unit=price, effective_from=date(2026, 12, 1),
                created_by=self.md)
        for mat in ("maize", "wheat"):
            CommissionConfig.objects.create(
                channel="sales_team", material_type=mat,
                product_size="10kg", commission_pct="10",
                effective_from=date(2026, 12, 1), created_by=self.md)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def hdr(self, who):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json",
                                **self.hdr(who))

    def get(self, who, path):
        return self.client.get(path, **self.hdr(who))

    def seed_sales_and_stock(self):
        # Stage 2: opening packs (sale debits to final stock below).
        for _u, _m, _n in ((self.sm, "maize", 11), (self.sm2, "wheat", 3),
                           (self.gm, "maize", 6), (self.gm, "wheat", 4)):
            SalesManagerStock.objects.create(
                officer=_u, material=_m, pack_size_kg=10, packs=_n)
        # SM maize sale 9000 -> expected 8100; SM2 wheat 10000 -> 9000.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 1,
                       "customer_name": "Adaeze",
                       "unit_price": "9000", "date": "2026-12-10"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("sm2", "/api/v1/reported-sales/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 1,
                       "customer_name": "Bola",
                       "unit_price": "10000", "date": "2026-12-10"})
        self.assertEqual(r.status_code, 201, r.content)
        # GM direct: maize 2x7500, wheat 1x8000, no commission.
        for mat, qty, price in (("maize", 2, "7500"), ("wheat", 1, "8000")):
            r = self.post("gm1", "/api/v1/direct-sales/",
                          {"material_type": mat, "product_size": "10kg",
                           "qty_sold": qty, "unit_price": price,
                           "amount_paid": str(int(price) * qty),
                           "payment_method": "cash",
                           "payment_status": "full",
                           "date": "2026-12-10", "buyer_name": "Walk-in"})
            self.assertEqual(r.status_code, 201, r.content)
        SalesManagerStock.objects.filter(officer=self.sm, material="maize").update(packs=10)
        SalesManagerStock.objects.filter(officer=self.sm2, material="wheat").update(packs=2)
        SalesManagerStock.objects.filter(officer=self.gm, material="maize").update(packs=4)
        SalesManagerStock.objects.filter(officer=self.gm, material="wheat").update(packs=3)

    def test_md_money_cards_only(self):
        self.seed_sales_and_stock()
        data = self.get("md1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b for b in data["balances"]}
        # Personal money cards only as cards; factory location rows
        # ride along tagged scope=location so dashboard card detail
        # reads the same rows the cards count (2026-12-30f).
        personal = {b["key"] for b in data["balances"]
                    if b.get("scope") != "location"}
        self.assertEqual(personal, {
            "direct_sales_wheat", "direct_sales_maize",
            "manager_sales_wheat", "manager_sales_maize",
            "total_sales_wheat", "total_sales_maize",
            "expected_goods_wheat", "expected_goods_maize",
            "money_in_hand"})
        self.assertTrue({"raw_store_bags", "clean_store_bags",
                         "finished_store_packs", "sales_packs",
                         "packs_in_hand"}
                        <= set(by_key))
        self.assertEqual(by_key["direct_sales_maize"]["quantity"], 15000)
        self.assertEqual(by_key["direct_sales_wheat"]["quantity"], 8000)
        self.assertEqual(by_key["manager_sales_maize"]["quantity"], 8100)
        self.assertEqual(by_key["manager_sales_wheat"]["quantity"], 9000)
        self.assertEqual(by_key["total_sales_maize"]["quantity"], 23100)
        self.assertEqual(by_key["total_sales_wheat"]["quantity"], 17000)
        # Unsold: SM maize 10x(9000-10%) + GM maize 4x7500; wheat alike.
        self.assertEqual(by_key["expected_goods_maize"]["quantity"], 111000)
        self.assertEqual(by_key["expected_goods_wheat"]["quantity"], 42000)
        money_rows = [b for b in data["balances"]
                      if b["unit"] == "naira"]
        self.assertTrue(all(len(b["label"].split()) == 2
                            for b in money_rows))
        hist_keys = {h["balance_key"] for h in data["history"]}
        self.assertTrue({"direct_sales_maize", "manager_sales_wheat",
                         "total_sales_maize"} <= hist_keys)

    def test_gm_cards_only_and_manager_money(self):
        self.seed_sales_and_stock()
        handover = MoneyHandover.objects.create(
            date=date(2026, 12, 11), sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash", amount=Decimal("8100"))
        MoneyHandoverReceipt.objects.create(
            handover=handover, amount=Decimal("8100"), actor=self.gm)
        data = self.get("gm1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b["quantity"] for b in data["balances"]}
        personal = {b["key"] for b in data["balances"]
                    if b.get("scope") != "location"}
        # Sarah 2027-01-02: ONE packs card per material
        # (packs_in_hand); goods_* was the same packs duplicated.
        self.assertEqual(personal, {
            "direct_sales_wheat", "direct_sales_maize",
            "manager_money_wheat", "manager_money_maize",
            "packs_in_hand", "bran_money"})
        self.assertEqual(by_key["direct_sales_maize"], 15000)
        self.assertEqual(by_key["direct_sales_wheat"], 8000)
        # Sender sold maize only, so all manager money is maize.
        self.assertEqual(by_key["manager_money_maize"], 8100)
        self.assertEqual(by_key["manager_money_wheat"], 0)
        packs_by_mat = {b["material"]: b["quantity"]
                        for b in data["balances"]
                        if b["key"] == "packs_in_hand"}
        self.assertEqual(packs_by_mat, {"maize": 4, "wheat": 3})
        hist_keys = {h["balance_key"] for h in data["history"]}
        self.assertIn("manager_money_maize", hist_keys)
        self.assertIn("packs_in_hand", hist_keys)
        # GM sends half his cash pool (23000 direct + 8100 manager)
        # to MD. Owner 2026-12-26: pending send stays in GM custody
        # until the MD accepts; only then does manager money halve.
        sent = MoneyHandover.objects.create(
            date=date(2026, 12, 12), sender=self.gm, recipient=self.md,
            route="gm_to_md", method="cash", amount=Decimal("15550"))
        data = self.get("gm1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b["quantity"] for b in data["balances"]}
        self.assertEqual(by_key["manager_money_maize"], 8100)
        MoneyHandoverReceipt.objects.create(
            handover=sent, amount=Decimal("15550"), actor=self.md)
        data = self.get("gm1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b["quantity"] for b in data["balances"]}
        self.assertEqual(by_key["manager_money_maize"], 4050)

    def test_milling_tiers(self):
        ProductionHolding.objects.create(officer=self.prod, material="maize",
                                         bags=40)
        cases = (("820", "ok", False), ("818", "warning", False),
                 ("815", "critical", True), ("960", "ok", False))
        for powder, level, flagged in cases:
            r = self.post("prod1", "/api/v1/milling-records/",
                          {"material": "maize", "bags_used": 10,
                           "powder_kg": powder, "date": "2026-12-10"})
            self.assertEqual(r.status_code, 201, r.content)
            data = r.json()["data"]
            self.assertEqual(data["expected_flour_kg"], 830)
            self.assertEqual(data["flag_level"], level, powder)
            self.assertEqual(data["flagged_for_md"], flagged, powder)
            self.assertEqual(data["review_status"],
                             "normal" if level == "ok" else "needs_review")
        from api_v1.models import Notification
        self.assertTrue(Notification.objects.filter(
            user_id=self.md.pk, kind="needs_review").exists())

    def test_cleaning_receive_and_close_transitions(self):
        job = CleaningJob.objects.create(
            date=date(2026, 12, 1), material="wheat", cleaner="Abdullahi",
            issued_bags=10, status="needs_review", counts_differ=True,
            issued_by=self.raw)
        # Bags with the cleaner (exact debit: no phantom stock).
        BagPosition.objects.create(material="wheat",
                                   location="cleaning", bags=10)
        # Partial receipt: stays In Progress, clean store credited.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{job.pk}/returns/",
                      {"clean_bags": 4, "return_type": "partial", "date": "2026-12-10"})
        self.assertEqual(r.status_code, 201, r.content)
        job.refresh_from_db()
        self.assertEqual(job.status, "in_progress")
        self.assertEqual(BagPosition.objects.get(
            material="wheat", location="clean_store").bags, 4)
        # Receiving the rest as Partial still stays In Progress; Final closes.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{job.pk}/returns/",
                      {"clean_bags": 6, "return_type": "final", "date": "2026-12-10"})
        self.assertEqual(r.status_code, 201, r.content)
        job.refresh_from_db()
        self.assertEqual(job.status, "closed")
        self.assertFalse(job.counts_differ)
        # Final return short: closed, difference recorded for MD.
        job2 = CleaningJob.objects.create(
            date=date(2026, 12, 1), material="maize", cleaner="Bello",
            issued_bags=10, status="needs_review", issued_by=self.raw)
        BagPosition.objects.create(material="maize",
                                   location="cleaning", bags=20)
        # Sarah 2026-12-29: final short needs shortage confirmation.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{job2.pk}/returns/",
                      {"clean_bags": 9, "is_final": True,
                       "date": "2026-12-10"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{job2.pk}/returns/",
                      {"clean_bags": 9, "is_final": True,
                       "shortage_confirmed": True,
                       "date": "2026-12-10"})
        self.assertEqual(r.status_code, 201, r.content)
        job2.refresh_from_db()
        self.assertEqual(job2.status, "shortage_waiting_md")
        self.assertTrue(job2.counts_differ)
        # Close button with empty body closes a differing job.
        job3 = CleaningJob.objects.create(
            date=date(2026, 12, 1), material="maize", cleaner="Bello",
            issued_bags=10, status="needs_review", issued_by=self.raw)
        # Short close without shortage confirmation stays open.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{job3.pk}/close/", {})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{job3.pk}/close/",
                      {"shortage_confirmed": True,
                       "shortage_reason": "Bags missing"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"],
                         "shortage_waiting_md")

    def test_staff_inventories_md_only(self):
        ProductionHolding.objects.create(officer=self.prod, material="wheat",
                                         bags=7)
        ProductionHolding.objects.create(officer=self.prod, material="maize",
                                         bags=5)
        r = self.get("md1", "/api/v1/staff-inventories/")
        self.assertEqual(r.status_code, 200, r.content)
        staff = r.json()["data"]
        prod = [s for s in staff if s["user"]["id"] == self.prod.pk][0]
        self.assertEqual(prod["role"], "production")
        wheat = {b["key"]: b["quantity"]
                 for b in prod["balances_by_material"]["wheat"]}
        maize = {b["key"]: b["quantity"]
                 for b in prod["balances_by_material"]["maize"]}
        self.assertEqual(wheat["clean_bags_in_hand"], 7)
        self.assertEqual(maize["clean_bags_in_hand"], 5)
        self.assertEqual(self.get("gm1", "/api/v1/staff-inventories/")
                         .status_code, 403)
        self.assertEqual(self.get("raw1", "/api/v1/staff-inventories/")
                         .status_code, 403)
