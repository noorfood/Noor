"""Pass3 additive aggregate fields: hero_chain, sm_liability,
md_totals, balance_captions, report charts/top_sellers/owed.

Presence, Decimal-string types and role gating (fail closed).
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bag_stock.models import (BagPosition, FinishedProductionStock,
                              FinishedStoreStock, ProductionHolding,
                              SalesManagerStock)
from commerce.models import ReportedCustomerPayment, ReportedSale
from finished_store.models import WarehouseDelivery
from pricing.models import PriceConfig
from sales.models import DirectSalePayment, SalesPerson, SalesResult

from .aggregates import dashboard_figures, report_summary
from .test_custody_batch import make_user

MONEY = re.compile(r"^-?\d+\.\d{2}$")


class Pass3AggregatesTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        for channel, mat, price in (
                ("sales_manager", "maize", "9000"),
                ("sales_manager", "wheat", "10000"),
                ("company", "maize", "7500"),
                ("company", "wheat", "8000")):
            PriceConfig.objects.create(
                channel=channel, material_type=mat, product_size="10kg",
                price_per_unit=price,
                effective_from=self.today - timedelta(days=30),
                created_by=self.md)
        BagPosition.objects.create(material="maize", location="raw_store",
                                   bags=10)
        BagPosition.objects.create(material="wheat", location="raw_store",
                                   bags=4)
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=3)
        # Pending production handover: still clean custody.
        BagPosition.objects.create(material="maize", location="transit",
                                   bags=2)
        BagPosition.objects.create(material="wheat", location="cleaning",
                                   bags=1)
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=7)
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=5)
        FinishedStoreStock.objects.create(material="wheat",
                                          pack_size_kg=10, packs=6)
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=10)
        SalesManagerStock.objects.create(officer=self.sm, material="wheat",
                                         pack_size_kg=10, packs=2)
        SalesManagerStock.objects.create(officer=self.gm, material="maize",
                                         pack_size_kg=10, packs=4)
        for status, mat, qty in (("accepted", "maize", 8),
                                 ("pending", "wheat", 9)):
            WarehouseDelivery.objects.create(
                warehouse_name="Kano depot", state="Kano",
                delivery_name="Supply", supply_to="Receiver",
                supply_to_phone="0800", driver_name="Driver",
                driver_phone="0801", quantity=qty, material_type=mat,
                date=self.today, recorded_by=self.fin, status=status)
        sale = ReportedSale.objects.create(
            date=self.today, material="maize", pack_size_kg=10, packs=2,
            unit_price=Decimal("9000"), total=Decimal("18000"),
            buyer="Ada", recorded_by=self.sm)
        for method, amount in (("cash", "5000"), ("transfer", "3000")):
            ReportedCustomerPayment.objects.create(
                sale=sale, date=self.today, method=method,
                amount=Decimal(amount), recorded_by=self.sm)
        DirectSalePayment.objects.create(
            date=self.today, material_type="wheat", qty_sold=1,
            unit_price=Decimal("8000"),
            total_sale_value=Decimal("8000"),
            amount_received_cash=Decimal("3000"),
            balance=Decimal("5000"), buyer_name="Bola",
            recorded_by=self.gm)
        person = SalesPerson.objects.create(
            name="Team Seller", channel="promoter", created_by=self.sm)
        SalesResult.objects.create(
            date=self.today, sales_person=person, material_type="maize",
            qty_sold=1, unit_price=Decimal("9000"), recorded_by=self.sm)

    def assertMoney(self, value):
        self.assertIsInstance(value, str)
        self.assertRegex(value, MONEY)

    def test_md_hero_chain_and_totals(self):
        figures = dashboard_figures("md", self.md)
        chain = {row["stage"]: row for row in figures["hero_chain"]}
        self.assertEqual(
            [row["stage"] for row in figures["hero_chain"]],
            ["raw", "clean", "production", "mill", "pack", "finished",
             "sales", "warehouse", "bran"])
        self.assertEqual(chain["raw"]["total"], "14.00")
        self.assertEqual(chain["clean"]["maize"], "5.00")  # incl transit
        self.assertEqual(chain["clean"]["total"], "6.00")
        self.assertEqual(chain["production"]["total"], "7.00")
        self.assertEqual(chain["pack"]["total"], "5.00")
        self.assertEqual(chain["finished"]["total"], "6.00")
        self.assertEqual(chain["sales"]["total"], "16.00")
        # Accepted only; pending warehouse packs stay finished-side.
        self.assertEqual(chain["warehouse"]["total"], "8.00")
        for row in figures["hero_chain"]:
            for key in ("maize", "wheat", "total"):
                self.assertMoney(row[key])
            self.assertIn(row["unit"], ("bags", "packs", "kg"))
        totals = figures["md_totals"]
        self.assertEqual(totals["company_packs"], "27.00")
        self.assertEqual(totals["company_maize"], "19.00")
        self.assertEqual(totals["company_wheat"], "8.00")
        # 2026-12-31: owed_total = Sales Managers + Warehouses +
        # General Manager; customer owed (SM own 10000 + team 9000
        # + direct 5000) is a subset, never added again.
        self.assertEqual(totals["customer_owed_total"], "24000.00")
        from decimal import Decimal as _D
        self.assertEqual(
            _D(totals["components"]["sales_managers"])
            + _D(totals["components"]["warehouses"])
            + _D(totals["components"]["general_manager"]),
            _D(totals["owed_total"]))
        self.assertEqual(totals["owed_total"],
                         totals["owed_to_company_total"])
        self.assertEqual(totals["owed_customers"], 2)
        self.assertEqual(totals["sales_week_packs"], "4.00")
        self.assertEqual(totals["sales_week_amount"], "35000.00")
        self.assertNotIn("sm_liability", figures)
        captions = figures["balance_captions"]
        self.assertEqual(captions["md_price"],
                         {"maize": "7500.00", "wheat": "8000.00"})
        self.assertEqual(captions["cash"], "8000.00")
        self.assertEqual(captions["transfer"], "3000.00")

    def test_sm_liability_and_captions(self):
        figures = dashboard_figures("sales_manager", self.sm)
        self.assertEqual([r["stage"] for r in figures["hero_chain"]],
                         ["sales"])
        liability = figures["sm_liability"]
        self.assertEqual(liability["packs"], "12.00")
        # 10 x 9000 + 2 x 10000 at MD prices.
        self.assertEqual(liability["amount"], "110000.00")
        self.assertIsNone(liability["price"])  # two MD prices held
        self.assertNotIn("md_totals", figures)
        captions = figures["balance_captions"]
        self.assertEqual(captions["md_price"]["maize"], "9000.00")
        self.assertEqual(captions["cash"], "5000.00")
        self.assertEqual(captions["transfer"], "3000.00")

    def test_sm_liability_missing_md_price_is_null_not_invented(self):
        PriceConfig.objects.filter(channel="sales_manager",
                                   material_type="wheat").delete()
        liability = dashboard_figures("sales_manager",
                                      self.sm)["sm_liability"]
        self.assertEqual(liability["packs"], "12.00")
        self.assertIsNone(liability["amount"])
        self.assertIsNone(liability["price"])

    def test_role_gating_fail_closed(self):
        cases = {"raw_store": (self.raw, ["raw", "clean", "bran"]),
                 "production": (self.prod,
                                ["production", "mill", "pack"]),
                 "finished_store": (self.fin, ["finished", "warehouse"])}
        for role, (user, stages) in cases.items():
            figures = dashboard_figures(role, user)
            self.assertEqual([r["stage"] for r in figures["hero_chain"]],
                             stages, role)
            self.assertNotIn("sm_liability", figures, role)
            self.assertNotIn("md_totals", figures, role)
            self.assertEqual(figures["balance_captions"],
                             {"md_price": None, "cash": None,
                              "transfer": None}, role)
        gm = dashboard_figures("gm", self.gm)
        self.assertIn("md_totals", gm)
        self.assertNotIn("sm_liability", gm)
        unknown = dashboard_figures("nobody", self.raw)
        self.assertEqual(unknown["hero_chain"], [])

    def test_report_charts_top_sellers_and_owed(self):
        out = report_summary(self.today, self.today, self.md, "md", {})
        charts = out["charts"]
        self.assertEqual(charts["sales_by_day"], [{
            "date": self.today.isoformat(), "packs": "4.00",
            "amount": "35000.00"}])
        share = {r["material"]: r for r in charts["share_by_material"]}
        self.assertEqual(share["maize"]["packs"], "3.00")
        self.assertEqual(share["maize"]["amount"], "27000.00")
        self.assertEqual(share["wheat"]["amount"], "8000.00")
        self.assertEqual([r["stage"] for r in charts["funnel"]],
                         ["raw", "clean", "production", "mill", "pack",
                          "finished", "sales", "warehouse", "bran"])
        funnel = {r["stage"]: r["count"] for r in charts["funnel"]}
        self.assertEqual(funnel["warehouse"], 2)
        ageing = {r["bucket"]: r for r in charts["ageing"]}
        self.assertEqual(ageing["0_7_days"]["amount"], "15000.00")
        self.assertEqual(ageing["0_7_days"]["count"], 2)
        self.assertEqual(ageing["over_60_days"]["amount"], "0.00")
        self.assertEqual(
            [(r["name"], r["amount"]) for r in out["top_sellers"]],
            [("Sm1", "18000.00"), ("Team Seller", "9000.00"),
             ("Gm1", "8000.00")])
        self.assertEqual(out["customer_owed_total"], "15000.00")
        self.assertEqual(out["owed_total"],
                         out["owed_to_company_total"])
        self.assertEqual(out["owed_customers"], 2)
        self.assertEqual(out["owed"]["count"], 2)
        for row in charts["sales_by_day"] + out["top_sellers"]:
            self.assertMoney(row["packs"]); self.assertMoney(row["amount"])

    def test_report_extras_scoped_to_own_sales_for_other_roles(self):
        out = report_summary(self.today, self.today, self.raw,
                             "raw_store", {})
        self.assertEqual(out["top_sellers"], [])
        self.assertEqual(out["owed_total"], "0.00")
        self.assertEqual(out["charts"]["sales_by_day"][0]["amount"],
                         "0.00")
        self.assertEqual(out["charts"]["share_by_material"], [])
