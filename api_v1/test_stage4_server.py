"""Stage 4: remaining medium/low server findings."""
import json
from datetime import date
from decimal import Decimal

from django.test import TestCase

from bag_stock.models import (CleaningJob, CleaningReturn, FinishedStockEvent,
                              MillingRecord, PackagingRecord)
from commerce.models import MoneyHandover, ReportedSale
from pricing.models import PriceConfig
from sales.models import DirectSalePayment

from .custody import custody_history, custody_payload
from .serializers import serialize
from .test_handover_workflow import PW, make_user


class Stage4Tests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/",
                             data=json.dumps({"username": username,
                                              "password": PW}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        return d.get("access_token") or d.get("token") or d["access"]

    def call(self, user, method, path, body=None):
        fn = getattr(self.client, method.lower())
        if method == "GET":
            return fn(path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[user]}")
        return fn(path, data=json.dumps(body or {}),
                  content_type="application/json",
                  HTTP_AUTHORIZATION=f"Bearer {self.tokens[user]}")

    def test_direct_sale_completed_label_no_review(self):
        sale = DirectSalePayment.objects.create(
            date=date.today(), material_type="maize", qty_sold=1,
            unit_price=7500, total_sale_value=7500, buyer_name="Amina",
            amount_received_cash=7500, recorded_by=self.gm,
            status="pending_md")
        gm = serialize(sale, "gm", user=self.gm)
        md = serialize(sale, "md", user=self.md)
        # Owner 2026-12-27: completed on save, nobody waits/reviews.
        for out in (gm, md):
            self.assertEqual((out["status"], out["viewer_status"],
                              out["status_label"]),
                             ("completed", "completed", "Completed"))

    def test_viewer_status_never_empty_and_money_expected_wording(self):
        sale = ReportedSale.objects.create(
            date=date.today(), material="maize", packs=1,
            pack_size_kg=10, unit_price=9000, total=9000,
            recorded_by=self.sm)
        out = serialize(sale, "sales_manager", user=self.sm)
        self.assertTrue(out["viewer_status"] and out["status_label"])
        mh = MoneyHandover.objects.create(
            date=date.today(), sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash", amount=100)
        out = serialize(mh, "gm", user=self.gm)
        self.assertEqual(out["expected_basis"], "cumulative_outstanding")
        self.assertIn("all outstanding", out["expected_label"])

    def test_direct_sale_customer_required(self):
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit=7500, effective_from=date.today(),
            created_by=self.md)
        r = self.call("gm1", "POST", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 1,
                       "amount_paid": "7500", "payment_method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("buyer_name", r.content.decode())

    def test_sync_invalid_item_status_and_summary(self):
        r = self.call("sm1", "POST", "/api/v1/sync/",
                      {"items": [{"client_id": "x"}]})
        self.assertEqual(r.status_code, 422, r.content)
        data = r.json()["data"]
        self.assertTrue(data["has_errors"] and data["errors"] == 1)

    def test_cleaning_counts_and_part_received_label(self):
        job = CleaningJob.objects.create(
            date=date.today(), material="maize", cleaner="C",
            issued_bags=20, status="received", issued_by=self.raw)
        CleaningReturn.objects.create(
            job=job, date=date.today(), clean_bags=8, received_by=self.raw)
        out = serialize(job, "raw_store", user=self.raw)
        self.assertEqual(out["status_label"], "Part received")
        self.assertEqual(out["returned_bags"], 8)
        self.assertEqual(out["difference_bags"], -12)
        self.assertIn("counts_differ", out)

    def test_normal_review_and_packaging_flag_fields(self):
        mill = MillingRecord.objects.create(
            date=date.today(), material="maize", shift="morning", bags=5,
            powder_kg=415, officer=self.prod)
        self.assertEqual(mill.review_status, "normal")
        out = serialize(mill, "production", user=self.prod)
        self.assertEqual(out["flag_level"], "ok")
        pack = PackagingRecord.objects.create(
            date=date.today(), material="maize", shift="morning",
            powder_used_kg=82, packs=8, pack_size_kg=10, officer=self.prod,
            review_status="needs_review", review_note="[warning] x")
        out = serialize(pack, "gm", user=self.gm)
        # Packaging tier removed (owner 2026-12-27): always normal,
        # even legacy rows flagged under the old tier.
        self.assertEqual(out["flag_level"], "normal")
        self.assertEqual(out["review_status"], "normal")
        self.assertFalse(out["flagged_for_gm"])
        self.assertFalse(out["flagged_for_md"])

    def test_custody_unique_keys_and_history_no_duplicates(self):
        payload = custody_payload(self.sm)
        keys = [b["unique_key"] for b in payload["balances"]]
        self.assertEqual(len(keys), len(set(keys)), keys)
        pack = PackagingRecord.objects.create(
            date=date.today(), material="maize", shift="morning",
            powder_used_kg=80, packs=8, pack_size_kg=10, officer=self.prod)
        FinishedStockEvent.objects.create(
            material="maize", pack_size_kg=10, packs=8, kind="packaged",
            recorded_by=self.prod, occurred_on=date.today(), packaging=pack)
        kinds = [h["kind"] for h in custody_history(self.prod)]
        self.assertNotIn("finished_event", kinds)
        self.assertIn("packaging", kinds)

    def test_money_confirm_records_receipt_partial_and_full(self):
        mh = MoneyHandover.objects.create(
            date=date.today(), sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash", amount=1000)
        r = self.call("gm1", "POST",
                      f"/api/v1/money-handovers/{mh.pk}/confirm/",
                      {"amount": "400", "password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["received_total"], "400.00")
        mh.refresh_from_db(); self.assertEqual(mh.status, "pending")
        r = self.call("gm1", "POST",
                      f"/api/v1/money-handovers/{mh.pk}/confirm/",
                      {"password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        mh.refresh_from_db(); self.assertEqual(mh.status, "confirmed")

    def test_store_count_and_team_defaults_plain_errors(self):
        r = self.call("fin1", "POST", "/api/v1/store-counts/",
                      {"material": "maize", "pack_size_kg": "10",
                       "counted_packs": 3})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("sm1", "POST", "/api/v1/team-members/",
                      {"name": "Team One"})
        self.assertEqual(r.status_code, 422, r.content)  # channel explicit
        r = self.call("sm1", "POST", "/api/v1/team-members/",
                      {"name": "Team One", "channel": "promoter"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("prod1", "POST", "/api/v1/finished-handovers/",
                      {"material": "maize", "packs": 0,
                       "pack_size_kg": "10"})
        self.assertNotIn("constraint", r.content.decode().lower())
        self.assertNotIn("fg_handover", r.content.decode())
