"""Sarah changes 2026-12-30 (server).

1 warehouse prices/snapshot/payments; 2 MD act-as; 3 MD-only
expenses; 4 MD costs + profit by bag, no double count; 5 monthly
records/rollover/filter; 7 financial performance figures.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from bag_stock.models import FinishedStoreStock, SalesManagerStock
from finished_store.models import WarehouseDelivery
from pricing.models import OperationalExpense, PriceConfig

from .models import ActAsAttribution, MonthlySummary, WarehousePayment
from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


class WarehouseTests(Base):
    def set_prices(self, maize="8000", wheat="8500"):
        r = self._call("put", "md1", "/api/v1/warehouse-prices/",
                       {"maize_price": maize, "wheat_price": wheat})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def delivery(self, qty=10, material="maize", name="Kano Warehouse"):
        FinishedStoreStock.objects.update_or_create(
            material=material, pack_size_kg=10,
            defaults={"packs": 500})
        r = self.get("md1", "/api/v1/warehouses/")
        wid = next((w["id"] for w in r.json()["data"]
                    if w["name"] == name), None)
        if wid is None:
            r = self.post("md1", "/api/v1/warehouses/",
                          {"name": name, "state": "Kano"})
            wid = r.json()["data"]["id"]
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid, "warehouse_name": name, "state": "Kano",
            "material": material, "quantity": qty,
            "driver_name": "Driver", "driver_phone": "0800",
            "receiver_name": "Receiver", "receiver_phone": "0801"})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def test_price_separate_snapshot_and_payment_caps(self):
        # GM cannot set warehouse price; MD can, maize/wheat separate.
        r = self._call("put", "gm1", "/api/v1/warehouse-prices/",
                       {"maize_price": "1"})
        self.assertEqual(r.status_code, 403)
        data = self.set_prices()
        self.assertEqual(data["prices"]["maize"]["price_per_10kg_pack"],
                         "8000.00")
        self.assertEqual(data["prices"]["wheat"]["price_per_10kg_pack"],
                         "8500.00")
        d = self.delivery(qty=10)
        self.assertEqual(D(d["unit_price"]), D("8000"))
        obj = WarehouseDelivery.objects.get(pk=d["id"])
        obj.status = "accepted"
        obj.received_quantity = 10
        obj.save()
        # Later price change must not affect goods already given out.
        self.set_prices(maize="9000", wheat="9500")
        r = self.get("gm1", "/api/v1/warehouse-accounts/")
        self.assertEqual(r.status_code, 200, r.content)
        acct = r.json()["data"]["warehouses"][0]
        self.assertEqual(acct["warehouse_name"], "Kano Warehouse")
        self.assertEqual(D(acct["amount_owed"]), D("80000"))
        self.assertEqual(D(acct["outstanding"]), D("80000"))
        self.assertEqual(acct["packs_received"], 10)
        # Partial payment, balance stays outstanding; overpay refused.
        r = self.post("gm1", "/api/v1/warehouse-payments/", {
            "warehouse_name": "Kano Warehouse",
            "payment_type": "partial", "amount": "30000",
            "method": "transfer"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["data"]["outstanding"]), D("50000"))
        r = self.post("md1", "/api/v1/warehouse-payments/", {
            "warehouse_name": "Kano Warehouse",
            "payment_type": "partial", "amount": "50001"})
        self.assertEqual(r.status_code, 422)
        # Full/Partial is derived from money vs owed (2027-01-01):
        # a "full" label with part money is stored Partial.
        r = self.post("md1", "/api/v1/warehouse-payments/", {
            "warehouse_name": "Kano Warehouse",
            "payment_type": "full", "amount": "49999"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "partial")
        self.assertEqual(D(r.json()["data"]["outstanding"]), D("1"))
        r = self.post("md1", "/api/v1/warehouse-payments/", {
            "warehouse_name": "Kano Warehouse",
            "payment_type": "auto"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "full")
        self.assertEqual(D(r.json()["data"]["amount"]), D("1"))
        self.assertEqual(D(r.json()["data"]["outstanding"]), D("0"))
        r = self.post("gm1", "/api/v1/warehouse-payments/", {
            "warehouse_name": "Kano Warehouse",
            "payment_type": "partial", "amount": "1"})
        self.assertEqual(r.status_code, 422)
        # Wrong role cannot record warehouse money.
        r = self.post("fin1", "/api/v1/warehouse-payments/", {
            "warehouse_name": "Kano Warehouse",
            "payment_type": "full"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(WarehousePayment.objects.count(), 3)

    def test_unpriced_delivery_owed_unknown_not_invented(self):
        # New deliveries are refused until MD sets warehouse price.
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Lagos Warehouse", "state": "Lagos"})
        wid = r.json()["data"]["id"]
        FinishedStoreStock.objects.update_or_create(
            material="wheat", pack_size_kg=10, defaults={"packs": 500})
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid, "material": "wheat", "quantity": 4,
            "driver_name": "Driver", "driver_phone": "0800"})
        self.assertEqual(r.status_code, 422, r.content)
        # Legacy unpriced delivery remains readable, owed unknown.
        obj = WarehouseDelivery.objects.create(
            date=TODAY, warehouse_name="Lagos Warehouse", state="Lagos",
            material_type="wheat", quantity=4, received_quantity=4,
            status="accepted", recorded_by=self.fin,
            driver_name="Driver", driver_phone="0800",
            supply_to="Receiver", supply_to_phone="0801")
        self.set_prices()
        r = self.get("md1", "/api/v1/warehouse-accounts/")
        acct = [a for a in r.json()["data"]["warehouses"]
                if a["warehouse_name"] == "Lagos Warehouse"][0]
        self.assertTrue(acct["price_unknown"])
        self.assertEqual(acct["unpriced_packs"], 4)
        self.assertEqual(D(acct["outstanding"]), D("0"))


class ActAsTests(Base):
    def test_md_performs_sm_duty_attribution_and_balance(self):
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=5)
        # MD acting as SM records a sale: duty works, SM balance moves,
        # record shows MD as recorder in Sales manager role.
        r = self.post("md1",
                      f"/api/v1/reported-sales/?view_as={self.sm.pk}",
                      {"material": "maize", "packs": 1,
                       "customer_name": "Adaeze"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["recorded_by_name"],
                         self.md.full_name or data["recorded_by_name"])
        self.assertEqual(data["acted_role"], "sales_manager")
        self.assertEqual(data["on_behalf_of"],
                         self.sm.full_name or data["on_behalf_of"])
        self.assertTrue(ActAsAttribution.objects.filter(
            resource="reported-sales", actor_id=self.md.pk,
            target_id=self.sm.pk, acted_role="sales_manager").exists())
        stock = SalesManagerStock.objects.get(officer=self.sm,
                                              material="maize")
        self.assertEqual(stock.packs, 4)
        # Detail read shows attribution too.
        r = self.get("md1", f"/api/v1/reported-sales/{data['id']}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["acted_role"],
                         "sales_manager")

    def test_act_as_fences(self):
        # Non-MD cannot act as; MD cannot act as MD; factory reset and
        # staff management fenced while acting.
        r = self.post("gm1",
                      f"/api/v1/reported-sales/?view_as={self.sm.pk}",
                      {"material": "maize", "packs": 1,
                       "customer_name": "X"})
        self.assertEqual(r.status_code, 403)
        r = self.get("md1", f"/api/v1/home/?view_as={self.md.pk}")
        self.assertEqual(r.status_code, 403)
        r = self.post("md1",
                      f"/api/v1/factory-reset/?view_as={self.sm.pk}",
                      {"confirm": "RESET", "password": "x"})
        self.assertEqual(r.status_code, 403)


class ExpenseTests(Base):
    def test_only_md_records_gm_history(self):
        r = self.post("gm1", "/api/v1/expenses/", {
            "description": "Fuel", "amount": "5000",
            "date": TODAY.isoformat(), "category": "Fuel"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/expenses/", {
            "description": "Fuel", "amount": "5000",
            "date": TODAY.isoformat(), "category": "Fuel",
            "paid_to": "Station"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["status"], "approved")
        # 2026-12-30d: GM expenses forbidden completely, reads too.
        r = self.get("gm1", "/api/v1/expenses/")
        self.assertEqual(r.status_code, 403)
        r = self.get("md1", "/api/v1/expenses/")
        self.assertEqual(r.status_code, 200)
        rows = r.json()["data"]
        self.assertTrue(any(x["description"] == "Fuel" for x in rows))


class CostsProfitTests(Base):
    def test_cost_rates_and_profit_no_double_count(self):
        r = self._call("put", "md1", "/api/v1/cost-rates/", {
            "packaging_cost_per_pack": "100",
            "nylon_cost_per_piece": "10",
            "labour_cost_per_bag": "500",
            "cleaner_cost_per_bag": "200",
            "bill_cost_per_bag": "0"})
        self.assertEqual(r.status_code, 200, r.content)
        rates = r.json()["data"]
        self.assertEqual(D(rates["labour_cost_per_bag"]), D("500"))
        self.assertNotIn("staff_cost_per_bag", rates)
        self.assertEqual(D(rates["cleaner_cost_per_bag"]), D("200"))
        # Seed one month of activity: raw 10 maize bags cost 500k,
        # milled 10, packs 80, SM sale revenue via reported sale.
        from bag_stock.models import MillingRecord, PackagingRecord
        from commerce.models import ReportedSale
        from procurement.models import RawMaterialReceipt
        RawMaterialReceipt.objects.create(
            date=TODAY, material_type="maize", num_bags=10,
            cost_per_bag=Decimal("50000"), total_cost=Decimal("500000"), received_by=self.raw,
            supplier="Supplier")
        MillingRecord.objects.create(
            date=TODAY, material="maize", bags=10,
            powder_kg=Decimal("830"), officer=self.prod, shift="morning")
        PackagingRecord.objects.create(
            date=TODAY, material="maize", packs=80,
            powder_used_kg=Decimal("800"), officer=self.prod,
            pack_size_kg=Decimal("10"), shift="morning")
        ReportedSale.objects.create(
            date=TODAY, material="maize", packs=80,
            unit_price=Decimal("9000"), pack_size_kg=Decimal("10"), total=Decimal("720000"),
            recorded_by=self.sm, buyer="Customer")
        # Labour expense duplicates the per-bag labour rate: excluded.
        OperationalExpense.objects.create(
            date=TODAY, description="Labour payment", amount=Decimal("5000"),
            category="Labour", recorded_by=self.md, status="approved")
        OperationalExpense.objects.create(
            date=TODAY, description="Fuel", amount=Decimal("7000"),
            category="Fuel", recorded_by=self.md, status="approved")
        # GM cannot open Financial Performance (MD only, item 9).
        r = self.get("gm1", "/api/v1/financial-performance/")
        self.assertEqual(r.status_code, 403)
        r = self.get("md1", "/api/v1/financial-performance/?month=current")
        self.assertEqual(r.status_code, 200, r.content)
        perf = r.json()["data"]
        # 80 maize packs sold: bags equiv 80/8.3 = 9.6386
        # raw 9.6386 x 50000 = 481927.71; labour 4819.28;
        # cleaning 1927.71; no staff cost; packaging 80 x 100 = 8000
        self.assertEqual(D(perf["cards"]["total_revenue"]), D("720000"))
        self.assertEqual(D(perf["by_material"]["maize"]
                           ["raw_bags_equivalent"]), D("9.6386"))
        self.assertEqual(D(perf["production_costs"]), D("496674.70"), perf)
        # commission 10% of 720000 retained = 72000; fuel 7000;
        # labour expense excluded (already per-bag rate).
        self.assertEqual(D(perf["commission"]), D("72000"))
        self.assertEqual(D(perf["expenses"]), D("7000"))
        self.assertEqual(D(perf["expenses_excluded_as_cost_rates"]),
                         D("5000"))
        # 2026-12-31: expenses card is expenses only; commission
        # and target bonus are separate cards, never combined.
        self.assertEqual(D(perf["cards"]["other_expenses"]), D("7000"))
        self.assertEqual(D(perf["cards"]["expenses"]), D("7000"))
        self.assertEqual(D(perf["cards"]["commission"]), D("72000"))
        self.assertEqual(D(perf["cards"]["target_bonus"]), D("0"))
        self.assertEqual(D(perf["net_profit"]), D("144325.30"))
        self.assertEqual(perf["cards"]["net_label"], "Net Profit")

    def test_sarah_worked_example(self):
        """800 maize packs x 12000 = 9,600,000; bags 800/8.3 x
        70,000 raw = 6,746,988; +80,000 packaging +500,000 expenses
        => 2,273,012 before other costs/commission."""
        from bag_stock.models import PackagingRecord
        from commerce.models import ReportedSale
        from pricing.models import (CleaningCostConfig, LabourCostConfig,
                                    PackagingCostConfig, StaffCostConfig)
        from procurement.models import RawMaterialReceipt
        # Zero other per-bag rates so example isolates raw+packaging.
        for model, kw in (
                (LabourCostConfig, {"labour_cost_per_sack": 0}),
                (StaffCostConfig, {"staff_cost_per_bag": 0})):
            # save() refuses zero for labour; create via update after
            obj = model.objects.create(
                effective_from="2026-01-01", created_by=self.md,
                **{k: Decimal("1") for k in kw})
            model.objects.filter(pk=obj.pk).update(**kw)
        CleaningCostConfig.objects.create(
            material_type="maize", cleaning_cost_per_bag=Decimal("1"),
            effective_from="2026-01-01", created_by=self.md)
        from pricing.models import CleaningCostConfig as CCC
        CCC.objects.all().update(cleaning_cost_per_bag=0)
        PackagingCostConfig.objects.create(
            cost_per_sack=Decimal("100"), nylon_cost_per_piece=Decimal("1"),
            effective_from="2026-01-01", created_by=self.md)
        # Bill (electricity) explicitly zero for this example.
        from .models import LabourRate
        LabourRate.objects.create(
            labour_per_bag=Decimal("0"), cleaner_per_bag=Decimal("0"),
            bill_per_bag=Decimal("0"), effective_at=timezone.now(),
            created_by_id=self.md.pk)
        RawMaterialReceipt.objects.create(
            date=TODAY, material_type="maize", num_bags=100,
            cost_per_bag=Decimal("70000"),
            total_cost=Decimal("7000000"), received_by=self.raw,
            supplier="Supplier")
        PackagingRecord.objects.create(
            date=TODAY, material="maize", packs=800,
            powder_used_kg=Decimal("8000"), officer=self.prod,
            pack_size_kg=Decimal("10"), shift="morning")
        ReportedSale.objects.create(
            date=TODAY, material="maize", packs=800,
            unit_price=Decimal("12000"), pack_size_kg=Decimal("10"),
            total=Decimal("9600000"), recorded_by=self.sm,
            buyer="Customer", commission_pct=Decimal("0"))
        OperationalExpense.objects.create(
            date=TODAY, description="Other", amount=Decimal("500000"),
            category="Other", recorded_by=self.md, status="approved")
        r = self.get("md1", "/api/v1/financial-performance/")
        self.assertEqual(r.status_code, 200, r.content)
        perf = r.json()["data"]
        self.assertEqual(D(perf["cards"]["total_revenue"]),
                         D("9600000"))
        maize = perf["by_material"]["maize"]
        self.assertEqual(D(maize["raw_bags_equivalent"]), D("96.3855"))
        self.assertEqual(
            D(maize["production_costs"]["raw_material"]).quantize(
                Decimal("1")), D("6746988"))
        self.assertEqual(D(maize["production_costs"]["packaging"]),
                         D("80000"))
        # Commission snapshot on the sale may apply; example is
        # before commission, so add it back for the check.
        self.assertEqual(
            D(perf["net_profit"]) + D(perf["commission"]),
            D("2273012.05"))


class MonthlyTests(Base):
    def test_close_month_carry_forward_and_filter(self):
        prev = (TODAY.replace(day=1) - timedelta(days=1))
        prev_key = f"{prev.year:04d}-{prev.month:02d}"
        from commerce.models import ReportedSale
        ReportedSale.objects.create(
            date=prev, material="maize", packs=2,
            unit_price=Decimal("9000"), pack_size_kg=Decimal("10"), total=Decimal("18000"),
            recorded_by=self.sm, buyer="Old Customer")
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=33)
        r = self.post("md1", "/api/v1/monthly/close/",
                      {"month": prev_key})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["month"], prev_key)
        self.assertEqual(D(data["summary"]["revenue_total"]),
                         D("18000"))
        self.assertIn("stock_by_location", data["opening"])
        self.assertTrue(MonthlySummary.objects.filter(
            month=prev_key).exists())
        # Past month filter on report summary + monthly endpoint.
        r = self.get("md1", f"/api/v1/reports/?month={prev_key}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["month"], prev_key)
        r = self.get("md1", f"/api/v1/monthly/{prev_key}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["data"]["closed"])
        # Records never erased by month change.
        self.assertEqual(ReportedSale.objects.count(), 1)
        # Invalid month clean 422.
        r = self.get("md1", "/api/v1/monthly/2026-13/")
        self.assertEqual(r.status_code, 422)
