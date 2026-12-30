"""Item 8 premium report aggregates (2026-12-30): each rebuilt
report page has its own server payload, month-filtered, maize/wheat
separate, figures on the Financial Performance basis."""
from decimal import Decimal

from django.utils import timezone

from bag_stock.models import CleaningJob, MillingRecord, PackagingRecord
from commerce.models import MoneyHandover, ReportedSale
from finished_store.models import WarehouseDelivery
from procurement.models import RawMaterialReceipt

from .test_corrections_20261229 import Base


def D(v):
    return Decimal(str(v))


class PremiumReportTests(Base):
    def figures(self, who, path):
        r = self.get(who, path)
        self.assertEqual(r.status_code, 200, (path, r.content))
        return r.json()["data"]["figures"]

    def seed(self):
        today = timezone.localdate()
        RawMaterialReceipt.objects.create(
            date=today, material_type="maize", supplier="Supplier A",
            num_bags=20, received_by=self.raw, cost_status="set",
            cost_per_bag=Decimal("70000"),
            total_cost=Decimal("1400000"))
        RawMaterialReceipt.objects.create(
            date=today, material_type="wheat", supplier="Supplier B",
            num_bags=10, received_by=self.raw, cost_status="pending")
        CleaningJob.objects.create(
            date=today, material="maize", cleaner="Cleaner One",
            issued_bags=15, issued_by=self.raw, status="in_progress")
        MillingRecord.objects.create(
            date=today, material="maize", bags=10,
            powder_kg=Decimal("830"), officer=self.prod,
            review_status="normal")
        MillingRecord.objects.create(
            date=today, material="wheat", bags=5,
            powder_kg=Decimal("400"), officer=self.prod,
            review_status="needs_review")
        PackagingRecord.objects.create(
            date=today, material="maize", powder_used_kg=Decimal("800"),
            packs=80, pack_size_kg=10, officer=self.prod)
        ReportedSale.objects.create(
            date=today, material="maize", pack_size_kg=10, packs=10,
            unit_price=Decimal("9000"), total=Decimal("90000"),
            buyer="Customer One", payment_status="full",
            amount_paid=Decimal("90000"), recorded_by=self.sm)
        MoneyHandover.objects.create(
            date=today, sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="transfer",
            amount=Decimal("50000"), status="pending",
            expected_amount=Decimal("90000"))
        WarehouseDelivery.objects.create(
            date=today, warehouse_name="Kano Warehouse", state="Kano",
            material_type="maize", quantity=10, received_quantity=8,
            shortage_qty=2, status="accepted", recorded_by=self.fin,
            driver_name="Driver", driver_phone="0800",
            supply_to="Receiver", supply_to_phone="0801",
            unit_price=Decimal("8000"))
        return today

    def test_company_flow_stages_material_split(self):
        self.seed()
        fig = self.figures("md1",
                           "/api/v1/reports/company-flow/?period=month")
        stages = {s["key"]: s for s in fig["stages"]}
        self.assertEqual(D(stages["raw_bought"]["maize"]), D(20))
        self.assertEqual(D(stages["raw_bought"]["wheat"]), D(10))
        self.assertEqual(D(stages["sent_to_clean"]["maize"]), D(15))
        self.assertEqual(D(stages["milled"]["total"]), D(15))
        self.assertEqual(D(stages["powder"]["maize"]), D(830))
        self.assertEqual(D(stages["packs_made"]["maize"]), D(80))
        self.assertEqual(D(stages["sold"]["maize"]), D(10))
        titles = [r["title"] for r in fig["records"]]
        self.assertIn("Supplier A", titles)
        self.assertIn("Cleaner One", titles)

    def test_production_yield_and_review(self):
        self.seed()
        fig = self.figures("gm1",
                           "/api/v1/reports/production/?period=month")
        maize = fig["by_material"]["maize"]
        self.assertEqual(D(maize["yield_kg_per_bag"]), D("83.00"))
        self.assertEqual(D(maize["expected_flour_kg"]), D(830))
        self.assertEqual(fig["by_material"]["wheat"]["needs_review"], 1)
        self.assertEqual(fig["totals"]["needs_review"], 1)
        self.assertTrue(fig["records"])

    def test_sales_channels_and_by_day_reconcile(self):
        self.seed()
        fig = self.figures("md1", "/api/v1/reports/sales/?period=month")
        channels = {c["key"]: c for c in fig["channels"]}
        self.assertEqual(D(channels["sales_managers"]["revenue"]),
                         D(90000))
        self.assertEqual(D(channels["warehouse"]["revenue"]), D(0))
        self.assertEqual(channels["warehouse"]["commission"], "0")
        days = fig["sales_by_day"]
        self.assertEqual([d["day"] for d in days],
                         ["Monday", "Tuesday", "Wednesday", "Thursday",
                          "Friday", "Saturday", "Sunday"])
        self.assertEqual(sum(D(d["total"]) for d in days),
                         D(fig["total_revenue"]))

    def test_money_trail_routes_and_pending(self):
        self.seed()
        fig = self.figures("md1",
                           "/api/v1/reports/money-trail/?period=month")
        routes = {r["key"]: r for r in fig["routes"]}
        self.assertEqual(D(routes["sales_to_gm"]["sent"]), D(50000))
        self.assertEqual(D(routes["sales_to_gm"]["pending"]), D(50000))
        self.assertEqual(D(routes["gm_to_md"]["sent"]), D(0))
        self.assertTrue(fig["records"])
        self.assertIn("→", fig["records"][0]["title"])

    def test_deliveries_owed_and_accounts(self):
        self.seed()
        fig = self.figures("gm1",
                           "/api/v1/reports/deliveries/?period=month")
        maize = fig["by_material"]["maize"]
        self.assertEqual(D(maize["received_packs"]), D(8))
        self.assertEqual(D(maize["shortage_packs"]), D(2))
        self.assertEqual(D(maize["amount_owed"]), D(64000))
        self.assertEqual(D(fig["totals"]["outstanding"]), D(64000))
        self.assertEqual(fig["accounts"][0]["warehouse_name"],
                         "Kano Warehouse")

    def test_month_filter_excludes_other_months(self):
        self.seed()
        fig = self.figures(
            "md1", "/api/v1/reports/company-flow/?month=2020-01")
        stages = {s["key"]: s for s in fig["stages"]}
        self.assertEqual(D(stages["raw_bought"]["total"]), D(0))
        self.assertEqual(fig["records"], [])

    def test_report_roles(self):
        self.seed()
        for path in ("company-flow", "money-trail", "production",
                     "sales", "deliveries"):
            r = self.get("raw1", f"/api/v1/reports/{path}/?period=month")
            self.assertIn(r.status_code, (403, 404), (path, r.content))
        # Unauthenticated is refused.
        r = self.client.get("/api/v1/reports/sales/?period=month")
        self.assertIn(r.status_code, (401, 403))
