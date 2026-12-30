"""Sarah 2026-12-30d server workstream.

Bill (electricity) cost per bag in Financial Performance, flexible
weighted procurement raw cost with MD pricing in Decisions,
warehouse result flow, GM expenses forbidden completely, act-as
Finished Goods balances (865 packs), sales-handover pending filter,
custody bag totals, Records History tabular export, month filters.
"""
import csv
import io
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from bag_stock.models import (BagPosition, FinishedStoreStock,
                              ProductionHolding, SalesGoodsHandover)
from commerce.models import ReportedSale
from finished_store.models import WarehouseDelivery
from pricing.models import PackagingCostConfig
from procurement.models import RawMaterialReceipt

from .models import LabourRate, Notification, WarehouseReturn
from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


class BillAndRawCostTests(Base):
    def set_costs(self, **extra):
        body = {"empty_sack_cost_per_pack": "100",
                "labour_cost_per_bag": "1500",
                "cleaner_cost_per_bag": "0",
                "bill_cost_per_bag": "800"}
        body.update(extra)
        r = self._call("put", "md1", "/api/v1/cost-rates/", body)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def receipt(self, bags, price, material="maize", on=None):
        return RawMaterialReceipt.objects.create(
            date=on or TODAY, material_type=material, num_bags=bags,
            cost_per_bag=Decimal(price),
            total_cost=Decimal(price) * bags,
            cost_status="approved", received_by=self.raw,
            supplier="Supplier")

    def sale(self, packs, material="maize", on=None, price="12000"):
        return ReportedSale.objects.create(
            date=on or TODAY, material=material, packs=packs,
            unit_price=Decimal(price), pack_size_kg=Decimal("10"),
            total=Decimal(price) * packs, recorded_by=self.sm,
            buyer="Customer", commission_pct=Decimal("0"))

    def test_sarah_example_8_packs_bill_labour_raw_sack(self):
        rates = self.set_costs()
        self.assertEqual(D(rates["bill_cost_per_bag"]), D("800"))
        self.assertEqual(D(rates["electricity_cost_per_bag"]), D("800"))
        self.receipt(10, "45000")
        self.sale(8)
        r = self.get("md1", "/api/v1/financial-performance/?month=current")
        self.assertEqual(r.status_code, 200, r.content)
        perf = r.json()["data"]
        maize = perf["by_material"]["maize"]
        parts = maize["production_costs"]
        # 8 packs / 8.3 = 0.9639 equivalent bags.
        self.assertEqual(D(maize["raw_bags_equivalent"]), D("0.9639"))
        self.assertEqual(D(parts["raw_material"]), D("43373.49"))
        self.assertEqual(D(parts["labour"]), D("1445.78"))
        self.assertEqual(D(parts["cleaner"]), D("0"))
        self.assertEqual(D(parts["bill"]), D("771.08"))
        self.assertEqual(D(parts["electricity"]), D("771.08"))
        self.assertEqual(D(parts["empty_sacks"]), D("800"))  # 100 x 8
        self.assertEqual(D(maize["production_cost_total"]),
                         D("46390.36"))
        self.assertEqual(D(perf["production_costs"]), D("46390.36"))
        self.assertEqual(maize["rates"]["bill_per_bag"], "800.00")
        self.assertEqual(perf["missing_rates"], [])

    def test_bill_unset_prompts_not_invented_zero(self):
        r = self._call("put", "md1", "/api/v1/cost-rates/", {
            "empty_sack_cost_per_pack": "100",
            "labour_cost_per_bag": "1500",
            "cleaner_cost_per_bag": "0"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNone(r.json()["data"]["bill_cost_per_bag"])
        self.receipt(10, "45000")
        self.sale(8)
        perf = self.get(
            "md1", "/api/v1/financial-performance/").json()["data"]
        self.assertIsNone(perf["production_costs"])
        self.assertIn("bill cost per bag (electricity)",
                      perf["missing_rates"])
        self.assertIn("bill", perf["missing_cost_prompt"])

    def test_weighted_procurement_beats_control_constant(self):
        # Two procurements at different prices: weighted 45,000.
        self.receipt(10, "40000")
        self.receipt(10, "50000")
        rates = self.set_costs(raw_maize_cost_per_bag="99999")
        self.assertEqual(D(rates["raw_material_cost_per_bag"]["maize"]),
                         D("45000"))
        self.assertEqual(rates["raw_cost_source"]["maize"],
                         "weighted_procurement")
        self.sale(8)
        perf = self.get(
            "md1", "/api/v1/financial-performance/").json()["data"]
        self.assertEqual(
            D(perf["by_material"]["maize"]["production_costs"]
              ["raw_material"]), D("43373.49"))

    def test_control_raw_only_fallback_before_any_procurement(self):
        rates = self.set_costs(raw_wheat_cost_per_bag="60000")
        self.assertEqual(D(rates["raw_material_cost_per_bag"]["wheat"]),
                         D("60000"))
        self.assertEqual(rates["raw_cost_source"]["wheat"],
                         "control_fallback")

    def test_past_month_frozen_against_later_cost_changes(self):
        prev = TODAY.replace(day=1) - timedelta(days=1)
        prev_key = f"{prev.year:04d}-{prev.month:02d}"
        LabourRate.objects.create(
            labour_per_bag=Decimal("1500"), cleaner_per_bag=Decimal("0"),
            bill_per_bag=Decimal("800"),
            effective_at=timezone.make_aware(
                timezone.datetime(prev.year, prev.month, 1)),
            created_by_id=self.md.pk)
        PackagingCostConfig.objects.create(
            cost_per_sack=Decimal("100"),
            nylon_cost_per_piece=Decimal("0"),
            effective_from=prev.replace(day=1), created_by=self.md)
        self.receipt(10, "45000", on=prev)
        self.sale(8, on=prev)
        perf = self.get(
            "md1",
            f"/api/v1/financial-performance/?month={prev_key}"
        ).json()["data"]
        self.assertEqual(D(perf["production_costs"]), D("46390.36"))
        # Later: dearer procurement dated in that month + new bill.
        self.receipt(100, "90000", on=prev)
        self.set_costs(bill_cost_per_bag="5000")
        perf2 = self.get(
            "md1",
            f"/api/v1/financial-performance/?month={prev_key}"
        ).json()["data"]
        self.assertEqual(D(perf2["production_costs"]), D("46390.36"))


class ProcurementPricingFlowTests(Base):
    def test_incoming_alerts_md_decisions_and_pricing(self):
        r = self.post("raw1", "/api/v1/raw-receipts/", {
            "material_type": "maize", "supplier": "Market Supplier",
            "num_bags": 12, "date": TODAY.isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        rid = r.json()["data"]["id"]
        # MD alerted, procurement officer is not the decider.
        notes = Notification.objects.filter(
            user_id=self.md.pk, kind="procurement_waiting_price")
        self.assertTrue(notes.exists())
        from .notifications import notification_needs_action
        self.assertTrue(notification_needs_action(notes.first()))
        # Decisions queue carries the row with its pricing endpoint.
        r = self.get("md1", "/api/v1/decisions/")
        self.assertEqual(r.status_code, 200, r.content)
        figures = r.json()["data"]["figures"]
        self.assertEqual(figures["raw_receipts_to_price"], 1)
        row = figures["procurement_to_price"][0]
        self.assertEqual(row["record_id"], rid)
        self.assertEqual(row["bags"], 12)
        self.assertEqual(row["action_path"],
                         f"/api/v1/raw-receipts/{rid}/cost/")
        # Only MD prices it.
        for who in ("gm1", "raw1"):
            r = self.post(who, f"/api/v1/raw-receipts/{rid}/cost/",
                          {"cost_per_bag": "45000"})
            self.assertEqual(r.status_code, 403, (who, r.content))
        # Bad price refused cleanly.
        r = self.post("md1", f"/api/v1/raw-receipts/{rid}/cost/",
                      {"cost_per_bag": "0"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("md1", f"/api/v1/raw-receipts/{rid}/cost/",
                      {"cost_per_bag": "45000"})
        self.assertEqual(r.status_code, 200, r.content)
        obj = RawMaterialReceipt.objects.get(pk=rid)
        self.assertEqual(obj.cost_status, "approved")
        self.assertEqual(obj.total_cost, Decimal("540000.00"))
        self.assertEqual(obj.cost_approved_by_id, self.md.pk)
        # Queue clears and the alert no longer needs action.
        figures = self.get("md1", "/api/v1/decisions/").json(
        )["data"]["figures"]
        self.assertEqual(figures["raw_receipts_to_price"], 0)
        self.assertEqual(figures["procurement_to_price"], [])
        self.assertFalse(notification_needs_action(notes.first()))


class WarehouseResultTests(Base):
    def setUp(self):
        super().setUp()
        r = self._call("put", "md1", "/api/v1/warehouse-prices/",
                       {"maize_price": "8000", "wheat_price": "8500"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.get("md1", "/api/v1/warehouses/")
        existing = [w for w in r.json()["data"]
                    if w["name"] == "Kano Warehouse"]
        if existing:
            self.wid = existing[0]["id"]
        else:
            r = self.post("md1", "/api/v1/warehouses/",
                          {"name": "Kano Warehouse", "state": "Kano"})
            self.assertEqual(r.status_code, 201, r.content)
            self.wid = r.json()["data"]["id"]
        FinishedStoreStock.objects.update_or_create(
            material="maize", pack_size_kg=10, defaults={"packs": 500})
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": self.wid, "warehouse_name": "Kano Warehouse",
            "state": "Kano", "material": "maize", "quantity": 20,
            "driver_name": "Driver", "driver_phone": "0800",
            "receiver_name": "Receiver", "receiver_phone": "0801"})
        self.assertEqual(r.status_code, 201, r.content)
        delivery = WarehouseDelivery.objects.get(pk=r.json()["data"]["id"])
        delivery.status = "accepted"
        delivery.received_quantity = 20
        delivery.save()

    def account(self):
        r = self.get("gm1", "/api/v1/warehouse-accounts/")
        self.assertEqual(r.status_code, 200, r.content)
        return [a for a in r.json()["data"]["warehouses"]
                if a["warehouse_name"] == "Kano Warehouse"][0]

    def test_result_sold_returned_partial_pending_then_accepted(self):
        # Money-first (2026-12-30f supersedes packs-first): old
        # payload claims 8 sold, 2 returned, Partial 40,000 at
        # 8,000/pack, so packs sold from money = 5 exactly and the
        # other 3 claimed packs stay unpaid with the warehouse.
        r = self.post("gm1", "/api/v1/warehouse-results/", {
            "warehouse_id": self.wid, "material": "maize",
            "packs_sold": 8, "returned_packs": 2,
            "payment_type": "partial", "amount_paid": "40000",
            "method": "transfer"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(D(data["packs_sold"]), D("5"))
        self.assertEqual(data["return_status"], "pending")
        acct = self.account()
        bm = acct["by_material"]["maize"]
        self.assertEqual(bm["received"], 20)
        self.assertEqual(D(bm["sold_packs"]), D("5"))
        self.assertEqual(bm["returned_pending"], 2)
        self.assertEqual(bm["returned_accepted"], 0)
        self.assertEqual(D(bm["still_hold"]), D("13"))
        self.assertEqual(D(bm["remaining_unpaid_packs"]), D("13"))
        self.assertEqual(D(acct["sold_packs"]), D("5"))
        self.assertEqual(D(acct["still_hold"]), D("13"))
        self.assertEqual(D(acct["paid"]), D("40000"))
        self.assertEqual(D(acct["owe"]), D("120000"))
        # Finished Goods accepts the return: packs come back once.
        ret = WarehouseReturn.objects.get(status="pending")
        r = self.post("fin1",
                      f"/api/v1/warehouse-returns/{ret.pk}/accept/", {})
        self.assertEqual(r.status_code, 200, r.content)
        acct = self.account()
        bm = acct["by_material"]["maize"]
        self.assertEqual(bm["returned_accepted"], 2)
        self.assertEqual(bm["returned_pending"], 0)
        self.assertEqual(D(bm["still_hold"]), D("13"))
        self.assertEqual(D(acct["owe"]), D("104000"))
        # Full result for 5 more sold, amount derived 5 x 8,000.
        r = self.post("md1", "/api/v1/warehouse-results/", {
            "warehouse_id": self.wid, "material": "maize",
            "packs_sold": 5, "returned_packs": 0,
            "payment_type": "full", "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["data"]["amount_paid"]), D("40000"))
        acct = self.account()
        self.assertEqual(D(acct["sold_packs"]), D("10"))
        self.assertEqual(D(acct["still_hold"]), D("8"))
        self.assertEqual(D(acct["paid"]), D("80000"))
        self.assertEqual(D(acct["owe"]), D("64000"))
        # Sold + returned beyond held is refused, nothing recorded.
        r = self.post("gm1", "/api/v1/warehouse-results/", {
            "warehouse_id": self.wid, "material": "maize",
            "packs_sold": 9, "returned_packs": 0,
            "payment_type": "full", "method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        # Wrong role cannot record a result.
        r = self.post("fin1", "/api/v1/warehouse-results/", {
            "warehouse_id": self.wid, "material": "maize",
            "packs_sold": 1, "payment_type": "full", "method": "cash"})
        self.assertEqual(r.status_code, 403)


class GmExpensesForbiddenTests(Base):
    def test_every_expense_endpoint_403_for_gm(self):
        r = self.post("md1", "/api/v1/expenses/", {
            "description": "Fuel", "amount": "5000",
            "date": TODAY.isoformat(), "category": "Fuel",
            "paid_to": "Station"})
        self.assertEqual(r.status_code, 201, r.content)
        eid = r.json()["data"]["id"]
        for method, path in (
                ("get", "/api/v1/expenses/"),
                ("get", f"/api/v1/expenses/{eid}/"),
                ("post", "/api/v1/expenses/"),
                ("post", f"/api/v1/expenses/{eid}/approve/"),
                ("post", f"/api/v1/expenses/{eid}/reject/"),
                ("post", f"/api/v1/expenses/{eid}/decision/")):
            r = (self.get("gm1", path) if method == "get" else
                 self._call(method, "gm1", path,
                            {"description": "X", "amount": "1",
                             "decision": "approved"}))
            self.assertEqual(r.status_code, 403, (method, path, r.content))
        # MD still reads; GM money summary carries no expense figures.
        self.assertEqual(self.get("md1", "/api/v1/expenses/").status_code,
                         200)
        r = self.get("gm1", "/api/v1/dashboards/general-manager/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNone(
            r.json()["data"]["figures"]["money"]["expenses"])


class ActAsFinishedGoodsTests(Base):
    def test_md_acting_fg_sees_real_865_packs(self):
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=500)
        FinishedStoreStock.objects.create(
            material="wheat", pack_size_kg=10, packs=365)
        for path in (f"/api/v1/custody/me/?view_as={self.fin.pk}",
                     f"/api/v1/dashboards/finished-store/"
                     f"?view_as={self.fin.pk}",
                     f"/api/v1/home/?view_as={self.fin.pk}",
                     f"/api/v1/staff/{self.fin.pk}/view-as/"):
            r = self.get("md1", path)
            self.assertEqual(r.status_code, 200, (path, r.content))
            self.assertNotIn(b"Unknown", r.content, path)
            data = r.json()["data"]
            totals = (data.get("totals")
                      or (data.get("figures") or {}).get("totals")
                      or {})
            self.assertEqual(D(totals["total_packs"]), D("865"),
                             (path, totals))
            balances = (data.get("balances")
                        or (data.get("figures") or {}).get("balances")
                        or [])
            packs = {b["material"]: b for b in balances
                     if b["key"] == "finished_store_packs"}
            self.assertEqual(D(packs["maize"]["total"]), D("500"), path)
            self.assertEqual(D(packs["wheat"]["total"]), D("365"), path)
            for row in packs.values():
                self.assertIsNotNone(row["available"])
                self.assertIsNotNone(row["pending"])


class PendingFilterAndTotalsTests(Base):
    def test_sales_handovers_status_pending_returns_9(self):
        for _ in range(9):
            SalesGoodsHandover.objects.create(
                date=TODAY, material="maize", pack_size_kg=10, packs=3,
                sent_by=self.fin, recipient=self.sm, status="pending")
        SalesGoodsHandover.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=3,
            sent_by=self.fin, recipient=self.sm, status="received",
            received_packs=3)
        for status in ("pending", "Pending",
                       "Waiting for your decision", "waiting"):
            r = self.get(
                "fin1",
                f"/api/v1/sales-handovers/?status={status}&limit=100")
            self.assertEqual(r.status_code, 200, r.content)
            body = r.json()
            self.assertEqual(body["total"], 9, (status, body))
            self.assertEqual(len(body["data"]), 9, status)
            self.assertTrue(all(x["status"] == "pending"
                                for x in body["data"]))
        r = self.get("fin1", "/api/v1/sales-handovers/?status=received")
        self.assertEqual(r.json()["total"], 1)

    def test_custody_bags_total_maize_plus_wheat_avail_pending(self):
        for material, location, bags in (
                ("maize", "raw_store", 30), ("wheat", "raw_store", 12),
                ("maize", "clean_store", 20), ("wheat", "clean_store", 5),
                ("maize", "cleaning", 4), ("wheat", "cleaning", 6)):
            BagPosition.objects.create(material=material,
                                       location=location, bags=bags)
        totals = self.custody("raw1")["totals"]
        self.assertEqual(D(totals["bags_available"]), D("67"))
        self.assertEqual(D(totals["bags_pending"]), D("10"))
        self.assertEqual(D(totals["bags_total"]), D("77"))
        self.assertEqual(
            D(totals["bags"]["by_material"]["maize"]["total"]), D("54"))
        self.assertEqual(
            D(totals["bags"]["by_material"]["wheat"]["total"]), D("23"))
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=6)
        ProductionHolding.objects.create(officer=self.prod,
                                         material="wheat", bags=4)
        totals = self.custody("prod1")["totals"]
        self.assertEqual(D(totals["bags_total"]), D("10"))
        self.assertEqual(D(totals["bags_available"]), D("10"))
        self.assertEqual(D(totals["bags_pending"]), D("0"))


class RecordsHistoryExportTests(Base):
    def test_csv_and_pdf_tabular_columns(self):
        ReportedSale.objects.create(
            date=TODAY, material="maize", packs=2,
            unit_price=Decimal("12000"), pack_size_kg=Decimal("10"),
            total=Decimal("24000"), recorded_by=self.sm, buyer="Adaeze")
        month = f"{TODAY.year:04d}-{TODAY.month:02d}"
        r = self.get("md1",
                     f"/api/v1/records-history/?month={month}&format=csv")
        self.assertEqual(r.status_code, 200, r.content)
        text = r.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0], ["Date", "Receipt", "Who", "Action",
                                   "To", "Material", "Qty",
                                   "Amount (NGN)", "Status"])
        self.assertTrue(any("Adaeze" in ",".join(row) for row in rows[1:]),
                        rows)
        r = self.get("md1",
                     f"/api/v1/records-history/?month={month}&format=pdf")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.content.startswith(b"%PDF"))
        for head in (b"(Date)", b"(Receipt)", b"(Who)", b"(Action)",
                     b"(To)", b"(Material)", b"(Qty)",
                     b"(Amount \\(NGN\\))", b"(Status)"):
            self.assertIn(head, r.content)
        self.assertEqual(
            self.get("gm1", "/api/v1/records-history/?format=csv"
                     ).status_code, 403)


class MonthFilterTests(Base):
    def test_dashboard_history_report_month(self):
        prev = TODAY.replace(day=1) - timedelta(days=1)
        prev_key = f"{prev.year:04d}-{prev.month:02d}"
        ReportedSale.objects.create(
            date=prev, material="maize", packs=3,
            unit_price=Decimal("12000"), pack_size_kg=Decimal("10"),
            total=Decimal("36000"), recorded_by=self.sm, buyer="Old")
        ReportedSale.objects.create(
            date=TODAY, material="maize", packs=5,
            unit_price=Decimal("12000"), pack_size_kg=Decimal("10"),
            total=Decimal("60000"), recorded_by=self.sm, buyer="New")
        SalesGoodsHandover.objects.create(
            date=prev, material="maize", pack_size_kg=10, packs=3,
            sent_by=self.fin, recipient=self.sm, status="pending")
        SalesGoodsHandover.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=3,
            sent_by=self.fin, recipient=self.sm, status="pending")
        # Dashboard month scopes month sales.
        r = self.get("md1", f"/api/v1/dashboards/md/?month={prev_key}")
        self.assertEqual(r.status_code, 200, r.content)
        figures = r.json()["data"]["figures"]
        self.assertEqual(figures["month"], prev_key)
        self.assertEqual(D(figures["month_sales_packs"]), D("3"))
        # History list month.
        r = self.get("fin1",
                     f"/api/v1/sales-handovers/?month={prev_key}")
        self.assertEqual(r.json()["total"], 1, r.content)
        # Report month.
        r = self.get("md1", f"/api/v1/reports/?month={prev_key}")
        self.assertEqual(r.status_code, 200, r.content)
        figures = r.json()["data"]["figures"]
        self.assertEqual(figures.get("month"), prev_key, figures.keys())
