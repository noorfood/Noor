"""Noor server fixes 2026-12-31.

1 Owed to company single source: Sales Managers (+team/customers),
  Warehouses unpaid packs, GM not yet sent to MD; components sum to
  total; SM->GM confirmation moves the component; GM->MD send is
  Pending (not GM debt, never MD owing), MD confirmation clears it;
  warehouse result payment reduces warehouse + total; same figures
  on MD money/dashboard/report summary/FP, month-aware.
2 FP: expenses/commission/target bonus separate, never combined;
  production cost maize/wheat dash only for an unset cost on packs
  sold, set cost shows amount or 0; chart data Direct/SM/Bran/
  Warehouse separate.
3 Shortage: MD OK confirm closes; MD reject reverses and staff can
  complete; detail status is shortage, not dispute Settle.
4 Labour: total labour money + rates remain; FP labour sold basis.
"""
from datetime import timedelta
from decimal import Decimal

from bag_stock.models import FinishedStoreStock, SalesGoodsHandover
from commerce.models import MoneyHandover, ReportedSale
from finished_store.models import WarehouseDelivery
from pricing.models import OperationalExpense, SalesTarget
from procurement.models import RawMaterialReceipt
from sales.models import DirectSalePayment

from . import aggregates as AG
from .changes_20261230 import current_month, shift_month
from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


class OwedToCompanyTests(Base):
    def owed(self, suffix=""):
        r = self.get("md1", f"/api/v1/money/summary/{suffix}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]["owed_to_company"]

    def seed(self):
        # SM sale: 1 maize pack, total 9000, commission 10% ->
        # expected company money 8100, customer unpaid inside it.
        ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=1,
            unit_price=Decimal("9000"), total=Decimal("9000"),
            recorded_by=self.sm, buyer="Adaeze",
            amount_paid=Decimal("0"))
        # Direct sale: total 15000, held 10000, customer unpaid 5000.
        DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=2,
            unit_price=Decimal("7500"),
            total_sale_value=Decimal("15000"),
            amount_received_cash=Decimal("10000"),
            balance=Decimal("5000"),
            buyer_name="Gate Buyer", recorded_by=self.gm)
        # Warehouse: 10 packs received at snapshot 8000 = 80000 owed.
        WarehouseDelivery.objects.create(
            date=TODAY, warehouse_name="Kano Warehouse", state="Kano",
            material_type="maize", quantity=10, received_quantity=10,
            status="accepted", unit_price=Decimal("8000"),
            recorded_by=self.fin, driver_name="Driver",
            driver_phone="0800", supply_to="Receiver",
            supply_to_phone="0801")

    def test_components_sum_and_transitions(self):
        self.seed()
        owed = self.owed()
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D("8100"))
        self.assertEqual(D(owed["components"]["warehouses"]),
                         D("80000"))
        # GM: direct-sale money received 10000 not sent to MD.
        # Customer unpaid 5000 is not GM debt.
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("10000"))
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("10000"))
        self.assertEqual(D(owed["direct_customer_unpaid"]),
                         D("5000"))
        self.assertEqual(
            sum(D(v) for v in owed["components"].values()),
            D(owed["owed_total"]))
        self.assertEqual(D(owed["owed_total"]), D("98100"))
        self.assertEqual(D(owed["md_owing"]), D("0"))

        # SM sends to GM: pending send stays with Sales Managers.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        owed = self.owed()
        self.assertEqual(D(owed["with_sales_managers"]), D("8100"))
        self.assertEqual(D(owed["gm_not_yet_sent_to_md"]), D("10000"))

        # GM confirms: component moves SM -> GM, total unchanged.
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/confirm/",
                      {"amount": "8100"})
        self.assertEqual(r.status_code, 200, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["with_sales_managers"]), D("0"))
        self.assertEqual(D(owed["gm_not_yet_sent_to_md"]), D("18100"))
        self.assertEqual(D(owed["owed_total"]), D("98100"))

        # GM sends SM money to MD: Pending at once, leaves GM debt
        # and the total; never MD owing.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100",
                       "source": "sales_manager_money"})
        self.assertEqual(r.status_code, 201, r.content)
        mid2 = r.json()["data"]["id"]
        owed = self.owed()
        self.assertEqual(D(owed["gm_not_yet_sent_to_md"]), D("10000"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("8100"))
        self.assertEqual(D(owed["md_owing"]), D("0"))
        self.assertEqual(D(owed["owed_total"]), D("90000"))

        # MD confirms: Pending clears, GM/total do not move again.
        r = self.post("md1", f"/api/v1/money-handovers/{mid2}/confirm/",
                      {"amount": "8100"})
        self.assertEqual(r.status_code, 200, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        self.assertEqual(D(owed["gm_to_md_confirmed"]), D("8100"))
        self.assertEqual(D(owed["gm_not_yet_sent_to_md"]), D("10000"))
        self.assertEqual(D(owed["owed_total"]), D("90000"))

    def test_warehouse_result_payment_reduces_warehouse_and_total(self):
        self.seed()
        before = self.owed()
        r = self.post("gm1", "/api/v1/warehouse-results/", {
            "warehouse_name": "Kano Warehouse", "material": "maize",
            "amount_paid": "30000", "payment_type": "partial",
            "method": "transfer"})
        self.assertIn(r.status_code, (200, 201), r.content)
        after = self.owed()
        self.assertEqual(D(after["warehouse_outstanding"]), D("50000"))
        self.assertEqual(
            D(before["owed_total"]) - D(after["owed_total"]),
            D("30000"))
        self.assertEqual(
            sum(D(v) for v in after["components"].values()),
            D(after["owed_total"]))

    def test_same_owed_on_dashboard_money_report_and_fp(self):
        self.seed()
        money = self.owed()
        r = self.get("md1", "/api/v1/dashboards/md/")
        dash = r.json()["data"]["figures"]["owed_to_company"]
        self.assertEqual(dash["owed_total"], money["owed_total"])
        self.assertEqual(dash["components"], money["components"])
        cards = r.json()["data"]["figures"]["cards"]
        self.assertEqual(
            D(cards["owed_with_warehouses"]["value"]), D("80000"))
        self.assertEqual(
            D(cards["owed_gm_not_yet_sent_to_md"]["value"]),
            D("10000"))
        r = self.get("md1", "/api/v1/reports/?period=all")
        self.assertEqual(r.status_code, 200, r.content)
        report = r.json()["data"]["figures"]
        self.assertEqual(report["owed_total"], money["owed_total"])
        self.assertEqual(report["owed"]["components"],
                         money["components"])
        r = self.get("md1", "/api/v1/financial-performance/")
        self.assertEqual(r.status_code, 200, r.content)
        fp = r.json()["data"]
        self.assertEqual(fp["owed_total"], money["owed_total"])
        self.assertEqual(fp["money_still_owed"], money["owed_total"])
        self.assertEqual(fp["owed_by_source"], money["components"])

    def test_owed_month_aware_outstanding_at_month_end(self):
        prev = shift_month(current_month(TODAY), -1)
        prev_date = TODAY.replace(day=1) - timedelta(days=1)
        ReportedSale.objects.create(
            date=prev_date, material="maize", pack_size_kg=10,
            packs=1, unit_price=Decimal("9000"),
            total=Decimal("9000"), recorded_by=self.sm,
            buyer="Adaeze", amount_paid=Decimal("0"))
        # Confirmed to the GM this month: last month it still sat
        # with Sales Managers; live it sits with the GM.
        handover = MoneyHandover.objects.create(
            date=TODAY, sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash",
            amount=Decimal("8100"), status="pending")
        r = self.post(
            "gm1", f"/api/v1/money-handovers/{handover.pk}/confirm/",
            {"amount": "8100"})
        self.assertEqual(r.status_code, 200, r.content)
        past = AG.owed_to_company(month=prev)
        self.assertEqual(D(past["with_sales_managers"]), D("8100"))
        self.assertEqual(D(past["gm_not_yet_sent_to_md"]), D("0"))
        self.assertEqual(past["month_basis"],
                         "outstanding_at_month_end")
        live = AG.owed_to_company()
        self.assertEqual(D(live["with_sales_managers"]), D("0"))
        self.assertEqual(D(live["gm_not_yet_sent_to_md"]), D("8100"))
        # Money summary for the past month agrees.
        past_money = self.owed(f"?month={prev}")
        self.assertEqual(past_money["owed_total"], past["owed_total"])
        self.assertEqual(past_money["components"], past["components"])


class FinancialPerformanceSeparateTests(Base):
    def set_costs(self, bill="0"):
        r = self._call("put", "md1", "/api/v1/cost-rates/", {
            "packaging_cost_per_pack": "100",
            "labour_cost_per_bag": "500",
            "cleaner_cost_per_bag": "200",
            "bill_cost_per_bag": bill})
        self.assertEqual(r.status_code, 200, r.content)

    def seed_sale(self):
        RawMaterialReceipt.objects.create(
            date=TODAY, material_type="maize", num_bags=10,
            cost_per_bag=Decimal("50000"),
            total_cost=Decimal("500000"), received_by=self.raw,
            supplier="Supplier")
        ReportedSale.objects.create(
            date=TODAY, material="maize", packs=80,
            unit_price=Decimal("9000"), pack_size_kg=Decimal("10"),
            total=Decimal("720000"), recorded_by=self.sm,
            buyer="Customer")

    def test_expenses_commission_bonus_separate_never_combined(self):
        self.set_costs()
        self.seed_sale()
        OperationalExpense.objects.create(
            date=TODAY, description="Fuel", amount=Decimal("7000"),
            category="Fuel", recorded_by=self.md, status="approved")
        # Fixed target bonus, target hit by the 80 packs sold.
        SalesTarget.objects.create(
            sales_manager=self.sm, material_type="maize",
            product_size="10kg", month=TODAY.month, year=TODAY.year,
            target_qty=10, bonus_kind="fixed",
            reward_amount=Decimal("3000"), created_by=self.md)
        r = self.get("md1", "/api/v1/financial-performance/")
        self.assertEqual(r.status_code, 200, r.content)
        fp = r.json()["data"]
        # Commission 10% of 720000; expenses fuel only; bonus 3000.
        self.assertEqual(D(fp["expenses"]), D("7000"))
        self.assertEqual(D(fp["cards"]["expenses"]), D("7000"))
        self.assertEqual(D(fp["cards"]["other_expenses"]), D("7000"))
        self.assertEqual(D(fp["commission"]), D("72000"))
        self.assertEqual(D(fp["cards"]["commission"]), D("72000"))
        self.assertEqual(D(fp["target_bonus"]), D("3000"))
        self.assertEqual(D(fp["cards"]["target_bonus"]), D("3000"))
        # Net deducts each once: revenue - production - 7000
        # - 72000 - 3000.
        self.assertEqual(
            D(fp["net_profit"]),
            D(fp["cards"]["total_revenue"])
            - D(fp["production_costs"]) - D("7000") - D("72000")
            - D("3000"))
        # Chart data: four sources separate.
        chart = {row["key"]: row for row in fp["chart_data"]}
        self.assertEqual(set(chart), {"direct", "sales_managers",
                                      "warehouse", "bran"})
        self.assertEqual(D(chart["sales_managers"]["amount"]),
                         D("720000"))
        self.assertEqual(D(chart["direct"]["amount"]), D("0"))
        self.assertEqual(D(chart["warehouse"]["amount"]), D("0"))
        self.assertEqual(D(chart["bran"]["amount"]), D("0"))
        self.assertEqual(chart["bran"]["unit"], "bags")
        # Labour deducted on sold basis: 80/8.3 x 500.
        self.assertEqual(D(fp["labour_cost_sold_basis"]),
                         D("4819.28"))
        self.assertEqual(
            D(fp["by_material"]["maize"]["production_costs"]
              ["labour"]), D("4819.28"))
        # Wheat: nothing sold, production cost is 0, not a dash.
        self.assertEqual(
            D(fp["by_material"]["wheat"]["production_cost_total"]),
            D("0"))
        self.assertEqual(D(fp["cards"]["production_cost_wheat"]),
                         D("0"))

    def test_production_cost_dash_only_unset_cost(self):
        # No bill (electricity) cost set; other costs set.
        r = self._call("put", "md1", "/api/v1/cost-rates/", {
            "packaging_cost_per_pack": "100",
            "labour_cost_per_bag": "500",
            "cleaner_cost_per_bag": "200"})
        self.assertEqual(r.status_code, 200, r.content)
        self.seed_sale()
        r = self.get("md1", "/api/v1/financial-performance/")
        fp = r.json()["data"]
        maize = fp["by_material"]["maize"]["production_costs"]
        self.assertIsNone(maize["bill"])
        self.assertIsNone(maize["electricity"])
        # Set costs beside it still show amounts.
        self.assertEqual(D(maize["labour"]), D("4819.28"))
        self.assertIsNotNone(maize["raw_material"])
        self.assertIsNone(
            fp["by_material"]["maize"]["production_cost_total"])
        # Wheat unsold: 0 even though costs are unset for it.
        self.assertEqual(
            D(fp["by_material"]["wheat"]["production_cost_total"]),
            D("0"))
        # Setting bill to 0 makes maize a real amount again.
        self.set_costs(bill="0")
        r = self.get("md1", "/api/v1/financial-performance/")
        fp = r.json()["data"]
        maize = fp["by_material"]["maize"]["production_costs"]
        self.assertEqual(D(maize["bill"]), D("0"))
        self.assertIsNotNone(
            fp["by_material"]["maize"]["production_cost_total"])


class ShortageDecisionTests(Base):
    def make_shortage(self):
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/sales-handovers/", {
            "material": "maize", "packs": 10, "pack_size_kg": 10,
            "recipient_id": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                      {"received_packs": 8, "entry_type": "final",
                       "shortage_confirmed": True,
                       "reason": "Two packs missing"})
        self.assertIn(r.status_code, (200, 201), r.content)
        return hid

    def test_detail_is_shortage_not_dispute_settle(self):
        hid = self.make_shortage()
        # Even with a legacy dispute stage stamped on the row, the
        # detail shows shortage status and no Settle action.
        SalesGoodsHandover.objects.filter(pk=hid).update(
            dispute_stage="with_gm_reconcile")
        r = self.get("gm1", f"/api/v1/sales-handovers/{hid}/")
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(out["status"], "shortage_waiting_md")
        self.assertEqual(out["status_label"],
                         "Shortage: waiting for MD")
        self.assertFalse(out.get("dispute_actions"))
        self.assertNotEqual(out.get("action_label"), "Settle")
        r = self.get("md1", f"/api/v1/sales-handovers/{hid}/")
        out = r.json()["data"]
        self.assertEqual(
            [a["label"] for a in out["md_actions"]],
            ["OK, close", "Send back for correction"])

    def test_md_ok_confirm_closes(self):
        hid = self.make_shortage()
        r = self.post(
            "md1", f"/api/v1/sales-handovers/{hid}/shortage-decision/",
            {"decision": "ok_confirm"})
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(out["status"], "closed_with_shortage")
        self.assertEqual(out["status_label"], "Closed with shortage")
        self.assertFalse(out.get("dispute_actions"))

    def test_md_reject_reverses_staff_can_complete(self):
        hid = self.make_shortage()
        stock = FinishedStoreStock.objects.get(
            material="maize", pack_size_kg=10)
        self.assertEqual(stock.packs, 10)  # 20 - 8 accepted - 2 short
        r = self.post(
            "md1", f"/api/v1/sales-handovers/{hid}/shortage-decision/",
            {"decision": "reject",
             "reason": "Recount: the two packs are there"})
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["shortage_qty"], 0)
        h = SalesGoodsHandover.objects.get(pk=hid)
        self.assertEqual(h.shortage_qty, 0)
        self.assertEqual(h.dispute_stage, "")
        stock.refresh_from_db()
        self.assertEqual(stock.packs, 12)  # shortage credited back
        # Staff complete the record: receiver accepts the rest.
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                      {"received_packs": 2, "entry_type": "final"})
        self.assertIn(r.status_code, (200, 201), r.content)
        h.refresh_from_db()
        self.assertEqual(h.received_packs, 10)
        self.assertIn(h.status, ("accepted", "received"))


class LabourPayloadTests(Base):
    def test_total_labour_money_and_rates_remain(self):
        r = self.post("md1", "/api/v1/labour/rates/",
                      {"labour_per_bag": "500",
                       "cleaner_per_bag": "100"})
        self.assertIn(r.status_code, (200, 201), r.content)
        from bag_stock.models import MillingRecord
        MillingRecord.objects.create(
            date=TODAY, material="maize", bags=10,
            powder_kg=Decimal("830"), officer=self.prod,
            shift="morning")
        r = self.get("md1", "/api/v1/labour/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(D(data["labour_per_bag"]), D("500"))
        self.assertEqual(D(data["cleaner_per_bag"]), D("100"))
        self.assertEqual(D(data["total_labour_money"]), D("5000"))
        self.assertEqual(D(data["total_cleaner_money"]), D("1000"))
        self.assertEqual(D(data["total_accrued"]), D("6000"))
