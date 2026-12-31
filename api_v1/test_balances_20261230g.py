"""Balances/sales basis 2026-12-30g.

Seeded large history with small custody: balances must be custody /
net still-hold, never history sums. Warehouse net, GM separate from
Sales Managers, one sales basis (direct completed/confirmed, team
not corrected, warehouse + bran received), owed components, MD net
rows with gross_sold, correction caps, bran total required.
"""
from decimal import Decimal

from bag_stock.models import SalesManagerStock
from commerce.models import ReportedCustomerPayment, ReportedSale
from finished_store.models import WarehouseDelivery
from production.models import BrandSale, BranReceipt
from sales.models import (DirectSaleFollowUpPayment, DirectSalePayment,
                          SalesPerson, SalesResult)

from . import aggregates as AG
from .balances import location_totals, sales_manager_rows
from .custody import md_balances
from .models import BranCollection, WarehousePayment, WarehouseReturn
from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


class WarehouseNetAndGmSeparateTests(Base):
    def test_warehouse_net_and_gm_not_in_sales(self):
        # Large history, small custody.
        for _ in range(30):
            ReportedSale.objects.create(
                date=TODAY, material="maize", pack_size_kg=10,
                packs=100, unit_price=Decimal("9000"),
                total=Decimal("900000"), recorded_by=self.sm)
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=5)
        SalesManagerStock.objects.create(
            officer=self.gm, material="maize", pack_size_kg=10, packs=7)
        WarehouseDelivery.objects.create(
            delivery_name="Run", supply_to="W", supply_to_phone="0800",
            warehouse_name="Kano Warehouse", state="Kano", driver_name="Driver", driver_phone="0800", quantity=100,
            received_quantity=100, material_type="maize", date=TODAY,
            recorded_by=self.fin, status="accepted")
        WarehousePayment.objects.create(
            warehouse_name="Kano Warehouse",
            warehouse_key="kano warehouse", amount=Decimal("180000"),
            payment_type="partial", date=TODAY,
            recorded_by_id=self.fin.pk, material="maize",
            unit_price=Decimal("9000"), sold_packs=Decimal("20"))
        WarehouseReturn.objects.create(
            warehouse_name="Kano Warehouse",
            warehouse_key="kano warehouse", material="maize", packs=10,
            accepted_packs=10, status="accepted", date=TODAY,
            recorded_by_id=self.fin.pk)
        WarehouseReturn.objects.create(
            warehouse_name="Kano Warehouse",
            warehouse_key="kano warehouse", material="maize", packs=3,
            accepted_packs=0, status="pending", date=TODAY,
            recorded_by_id=self.fin.pk)
        loc = location_totals()
        self.assertEqual(D(loc["sales_packs"]["maize"]["total"]), 5)
        self.assertEqual(D(loc["gm_packs"]["maize"]["total"]), 7)
        wh = loc["warehouse_packs"]["maize"]
        # 100 received - 20 sold - 10 returned accepted = 70 total;
        # 3 return-pending inside it, available/still-hold 67.
        self.assertEqual(D(wh["total"]), 70)
        self.assertEqual(D(wh["pending"]), 3)
        self.assertEqual(D(wh["available"]), 67)
        row = [r for r in sales_manager_rows(loc)
               if r["material"] == "maize"][0]
        self.assertEqual(D(row["total"]), 5)


class SalesBasisTests(Base):
    def seed_sales(self):
        ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=2,
            unit_price=Decimal("9000"), total=Decimal("18000"),
            amount_paid=Decimal("10000"), recorded_by=self.sm)
        person = SalesPerson.objects.create(
            name="Team One", channel="promoter", created_by=self.sm)
        SalesResult.objects.create(
            date=TODAY, sales_person=person, material_type="maize",
            qty_sold=3, unit_price=Decimal("9000"),
            gross_value=Decimal("27000"),
            net_due_to_company=Decimal("24300"),
            amount_returned=Decimal("20000"), recorded_by=self.sm)
        SalesResult.objects.create(
            date=TODAY, sales_person=person, material_type="maize",
            qty_sold=50, unit_price=Decimal("9000"),
            gross_value=Decimal("450000"), is_corrected=True,
            recorded_by=self.sm)
        sale = DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=4,
            unit_price=Decimal("7500"),
            total_sale_value=Decimal("30000"),
            amount_received_cash=Decimal("20000"), balance=Decimal("10000"),
            payment_type="partial", recorded_by=self.gm)
        # Legacy non-completed direct row via bulk update bypass.
        bad = DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=90,
            unit_price=Decimal("7500"),
            total_sale_value=Decimal("675000"),
            amount_received_cash=Decimal("675000"), recorded_by=self.gm)
        DirectSalePayment.objects.filter(pk=bad.pk).update(
            status="pending")
        WarehouseDelivery.objects.create(
            delivery_name="Run", supply_to="W", supply_to_phone="0800",
            warehouse_name="Kano Warehouse", state="Kano", driver_name="Driver", driver_phone="0800", quantity=20,
            received_quantity=20, material_type="maize", date=TODAY,
            recorded_by=self.fin, status="accepted")
        WarehousePayment.objects.create(
            warehouse_name="Kano Warehouse",
            warehouse_key="kano warehouse", amount=Decimal("45000"),
            payment_type="partial", date=TODAY,
            recorded_by_id=self.fin.pk, material="maize",
            unit_price=Decimal("9000"), sold_packs=Decimal("5"))
        BrandSale.objects.create(
            date=TODAY, material_type="maize", qty_sacks=6,
            buyer_name="Bran Buyer", price_per_sack=Decimal("1000"),
            total_amount=Decimal("6000"), payment_method="cash",
            amount_cash=Decimal("4000"), recorded_by=self.gm)
        return sale

    def test_channel_totals_one_basis(self):
        self.seed_sales()
        ch = AG.sales_channel_totals(None, None)
        # packs 2+3+4+5=14 (bran bags excluded, corrected team and
        # pending direct excluded); amount 18000+27000+30000+45000
        # +4000 bran received.
        self.assertEqual(D(ch["total_packs"]), 14)
        self.assertEqual(D(ch["total_amount"]), Decimal("124000"))
        self.assertEqual(D(ch["bran"]["bags"]), 6)
        self.assertEqual(D(ch["bran"]["packs"]), 0)

    def test_report_section_team_and_direct_basis(self):
        self.seed_sales()
        specs = {s[0]: s for s in AG._SECTION_SPECS}
        team = AG._section(specs["team_results"], None, None,
                           self.md, "md", {})
        self.assertEqual(team["count"], 1)
        direct = AG._section(specs["direct_sales"], None, None,
                             self.md, "md", {})
        self.assertEqual(direct["count"], 1)

    def test_owed_components_sum(self):
        self.seed_sales()
        owed = AG.owed_to_company()
        self.assertEqual(D(owed["owed_total"]),
                         D(owed["owed_to_company_total"]))
        # 2026-12-31: three disjoint components sum to the total.
        self.assertEqual(
            D(owed["owed_total"]),
            D(owed["components"]["sales_managers"])
            + D(owed["components"]["warehouses"])
            + D(owed["components"]["general_manager"]))

    def test_md_rows_net_with_gross(self):
        self.seed_sales()
        rows = {r["key"]: r for r in md_balances()}
        direct = rows["direct_sales_maize"]
        self.assertEqual(direct["basis"], "net_held")
        self.assertEqual(D(direct["gross_sold"]), Decimal("30000"))
        # Collected 20,000, nothing received by MD yet.
        self.assertEqual(D(direct["total"]), Decimal("20000"))

    def test_fp_collected_includes_followups(self):
        sale = self.seed_sales()
        DirectSaleFollowUpPayment.objects.create(
            sale=sale, date=TODAY, amount=Decimal("3000"),
            method="cash", recorded_by=self.gm)
        reported = ReportedSale.objects.get()
        ReportedCustomerPayment.objects.create(
            sale=reported, date=TODAY, amount=Decimal("2000"),
            method="cash", recorded_by=self.sm)
        r = self.get("md1", "/api/v1/financial-performance/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(D(data["followup_collected"]["direct"]), 3000)
        self.assertEqual(D(data["followup_collected"]["reported"]), 2000)
        self.assertEqual(data["warehouse_owed_scope"],
                         "outstanding_at_period_end")


class CapTests(Base):
    def test_bran_confirm_requires_total_and_caps(self):
        BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=10,
            received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/", {
            "material": "maize", "customer_name": "C",
            "customer_phone": "0800", "bags": 2})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/", {
            "amount_paid": "4000", "payment_status": "partial",
            "payment_method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/", {
            "amount_paid": "12000", "total_amount": "10000",
            "payment_status": "partial", "payment_method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/", {
            "amount_paid": "4000", "total_amount": "10000",
            "payment_status": "partial", "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        # Follow-up capped at owing 6,000.
        r = self.post("gm1", f"/api/v1/bran-collections/{cid}/payments/", {
            "amount": "7000", "payment_type": "partial",
            "method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)

    def test_bran_followup_no_total_requires_total(self):
        coll = BranCollection.objects.create(
            material="maize", customer_name="C", bags=2,
            status="confirmed", amount_paid=Decimal("1000"),
            payment_status="partial", recorded_by_id=self.raw.pk)
        r = self.post("gm1",
                      f"/api/v1/bran-collections/{coll.pk}/payments/", {
                          "amount": "500", "payment_type": "partial",
                          "method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("gm1",
                      f"/api/v1/bran-collections/{coll.pk}/payments/", {
                          "amount": "500", "total_amount": "3000",
                          "payment_type": "partial", "method": "cash"})
        self.assertIn(r.status_code, (200, 201), r.content)
        coll.refresh_from_db()
        self.assertEqual(coll.total_amount, Decimal("3000"))


class CorrectionCapTests(Base):
    def correct(self, who, resource, record_id, fields):
        r = self.post(who, "/api/v1/record-corrections/", {
            "resource": resource, "record_id": record_id,
            "requested_change": "Fix figure", "reason": "Miscount",
            "proposed_fields": fields,
            "discussed_with_receiver": True})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("md1",
                      f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        return self.patch(
            who, f"/api/v1/record-corrections/{cid}/apply/",
            {"fields": fields})

    def test_team_qty_cap_remaining_plus_old(self):
        from sales.models import SalesDistributionRecord
        person = SalesPerson.objects.create(
            name="Team One", channel="promoter", created_by=self.sm)
        SalesDistributionRecord.objects.create(
            date=TODAY, sales_person=person, material_type="maize",
            qty_given=10, recorded_by=self.sm)
        result = SalesResult.objects.create(
            date=TODAY, sales_person=person, material_type="maize",
            qty_sold=3, qty_returned=2, unit_price=Decimal("9000"),
            gross_value=Decimal("27000"), recorded_by=self.sm)
        # Remaining 5 + old 5 = cap 10; 11 sold refused.
        r = self.correct("sm1", "team-results", result.pk,
                         {"qty_sold": 11})
        self.assertEqual(r.status_code, 422, r.content)
        result.refresh_from_db()
        self.assertEqual(result.qty_sold, 3)

    def test_warehouse_amount_cap_owed_plus_old(self):
        WarehouseDelivery.objects.create(
            delivery_name="Run", supply_to="W", supply_to_phone="0800",
            warehouse_name="Kano Warehouse", state="Kano",
            driver_name="Driver", driver_phone="0800", quantity=10,
            received_quantity=10, material_type="maize", date=TODAY,
            recorded_by=self.fin, status="accepted")
        payment = WarehousePayment.objects.create(
            warehouse_name="Kano Warehouse",
            warehouse_key="kano warehouse", amount=Decimal("45000"),
            payment_type="partial", date=TODAY,
            recorded_by_id=self.fin.pk, material="maize",
            unit_price=Decimal("9000"), sold_packs=Decimal("5"))
        # Delivery value unknown price -> owe may be 0; cap is
        # owe + old 45,000, so 90,000 refused either way unless
        # delivery priced. Seed price via update to price owe:
        WarehouseDelivery.objects.all().update(
            unit_price=Decimal("9000"))
        # Now owe = 90,000 - 45,000 = 45,000; cap 90,000.
        r = self.correct("fin1", "warehouse-payments", payment.pk,
                         {"amount": "99000"})
        self.assertEqual(r.status_code, 422, r.content)
        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal("45000"))
