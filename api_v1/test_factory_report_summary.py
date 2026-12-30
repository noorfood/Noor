"""Owner 2026-12-26: MD+GM report summary = ALL factory activity."""
import json
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from api_v1.models import BranCollection, RecordCorrection
from bag_stock.models import (CleaningJob, CleaningReturn,
                              FinishedHandover, MillingRecord,
                              PackagingRecord, ProductionTransfer,
                              SalesGoodsHandover)
from commerce.models import MoneyHandover, ReportedSale
from finished_store.models import Warehouse, WarehouseDelivery
from pricing.models import OperationalExpense
from procurement.models import RawMaterialReceipt
from production.models import BrandSale, BranReceipt
from sales.models import DirectSalePayment

from .test_handover_workflow import PW, make_user

SECTIONS = ["raw_receipts", "cleaning_jobs", "cleaning_returns",
            "clean_to_production", "milling", "packaging",
            "finished_handovers", "sales_handovers",
            "team_distributions", "team_results", "reported_sales",
            "direct_sales", "money_handovers", "bran_receipts",
            "bran_collections", "bran_sales", "expenses",
            "warehouse_deliveries", "store_counts", "corrections",
            "money_corrections", "handovers", "stock_positions",
            "money_positions", "aged_waiting"]


class FactoryReportSummaryTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.today = timezone.localdate()
        t = self.today
        RawMaterialReceipt.objects.create(
            date=t, material_type="maize", supplier="S", num_bags=100,
            received_by=self.raw)
        RawMaterialReceipt.objects.create(
            date=t - timedelta(days=40), material_type="wheat",
            supplier="Old", num_bags=7, received_by=self.raw)
        job = CleaningJob.objects.create(
            date=t, material="maize", cleaner="C", issued_bags=50,
            issued_by=self.raw)
        CleaningReturn.objects.create(
            job=job, date=t, input_bags_accounted=50, clean_bags=48,
            received_by=self.raw)
        ProductionTransfer.objects.create(
            date=t, material="maize", bags=40, sent_by=self.raw,
            recipient=self.prod, status="accepted")
        MillingRecord.objects.create(
            date=t, material="maize", bags=10, powder_kg=830,
            officer=self.prod)
        PackagingRecord.objects.create(
            date=t, material="maize", powder_used_kg=800, packs=80, pack_size_kg=10,
            officer=self.prod)
        FinishedHandover.objects.create(
            date=t, material="maize", packs=80, received_packs=80, pack_size_kg=10,
            sent_by=self.prod, recipient=self.fin, status="accepted")
        SalesGoodsHandover.objects.create(
            date=t, material="maize", packs=30, pack_size_kg=10, sent_by=self.fin,
            recipient=self.sm, status="received")
        ReportedSale.objects.create(
            date=t, material="maize", packs=20, pack_size_kg=10, unit_price=9000,
            total=180000, commission_pct=10, commission_amount=18000,
            expected_company_amount=162000, buyer="B",
            recorded_by=self.sm)
        DirectSalePayment.objects.create(
            date=t, material_type="wheat", qty_sold=5, unit_price=9500,
            total_sale_value=47500, amount_received_cash=47500,
            buyer_name="D", recorded_by=self.gm, status="confirmed")
        MoneyHandover.objects.create(
            date=t, sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash", amount=162000, status="pending")
        BranReceipt.objects.create(
            date=t, material_type="maize", qty_sacks=12,
            received_by=self.raw)
        BranCollection.objects.create(
            material="maize", customer_name="BC", bags=3,
            recorded_by_id=self.raw.pk, status="confirmed",
            amount_paid=Decimal("6000"))
        BrandSale.objects.create(
            date=t, material_type="maize", qty_sacks=3, buyer_name="BC",
            price_per_sack=2000, total_amount=6000, recorded_by=self.raw)
        OperationalExpense.objects.create(
            date=t, description="Fuel", amount=5000,
            recorded_by=self.gm, status="approved")
        wh = Warehouse.objects.create(name="Kano WH")
        WarehouseDelivery.objects.create(
            warehouse=wh, warehouse_name="Kano WH", state="Kano",
            date=t, quantity=10, material_type="maize",
            supply_to="Kano", supply_to_phone="080", driver_name="Dr",
            driver_phone="081", recorded_by=self.fin,
            status="accepted")
        RecordCorrection.objects.create(
            requested_by_id=self.sm.pk, resource="reported-sales",
            record_id=1, requested_change="x", status="pending")
        self.tokens = {}
        for name in ("md1", "gm1", "sm1"):
            r = self.client.post("/api/v1/auth/login/", data=json.dumps(
                {"username": name, "password": PW,
                 "device_id": f"dev-{name}"}),
                content_type="application/json")
            self.assertEqual(r.status_code, 200, r.content)
            self.tokens[name] = r.json()["data"]["access"]

    def get(self, who, path):
        r = self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]

    def test_md_gm_all_sections_all_periods_totals(self):
        for who in ("md1", "gm1"):
            for period in ("daily", "weekly", "monthly", "all"):
                fig = self.get(who, f"/api/v1/reports/?period={period}")
                factory = fig["factory"]
                for section in SECTIONS:
                    if who == "gm1" and section == "expenses":
                        # 2026-12-30d: GM expenses forbidden completely.
                        self.assertNotIn(section, factory["sections"])
                        continue
                    self.assertIn(section, factory["sections"],
                                  (who, period, section))
                act = factory["activity"]
                self.assertEqual(
                    act["milling"]["totals"]["powder_kg"], "830.00")
                self.assertEqual(
                    act["packaging"]["by_material"]["maize"]["packs"],
                    "80.00")
                self.assertEqual(
                    act["reported_sales"]["totals"]["total"],
                    "180000.00")
                self.assertEqual(
                    act["direct_sales"]["totals"]["total_sale_value"],
                    "47500.00")
                if who == "md1":
                    self.assertEqual(
                        act["expenses"]["totals"]["amount"], "5000.00")
                else:
                    self.assertNotIn("expenses", act)
                self.assertEqual(act["bran_sales"]["count"], 1)
                self.assertEqual(act["corrections"]["count"], 1)
                self.assertIn("stock_positions", factory)
                self.assertIn("money_positions", factory)
                self.assertIn("aged_waiting", factory)
                self.assertGreaterEqual(fig["handover_count"], 4)
            # Period scoping: 40-day-old receipt only in all.
            daily = self.get(who, "/api/v1/reports/?period=daily")
            self.assertEqual(daily["factory"]["activity"]
                             ["raw_receipts"]["totals"]["num_bags"],
                             "100.00")
            allp = self.get(who, "/api/v1/reports/?period=all")
            self.assertEqual(allp["factory"]["activity"]
                             ["raw_receipts"]["totals"]["num_bags"],
                             "107.00")
            # Dedicated endpoints carry the same factory section.
            for path in ("/api/v1/reports/weekly/",
                         "/api/v1/reports/monthly-snapshot/",
                         "/api/v1/reports/daily-records/"):
                self.assertIn("factory", self.get(who, path), path)

    def test_other_role_own_rows_only(self):
        # Stage 3 owner rule: full factory report is MD+GM only.
        r = self.client.get("/api/v1/reports/?period=all",
                            HTTP_AUTHORIZATION=
                            f"Bearer {self.tokens['sm1']}")
        self.assertEqual(r.status_code, 403, r.content)
