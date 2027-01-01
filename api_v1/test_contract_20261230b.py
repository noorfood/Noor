"""Contract 2026-12-30b + cover dashboard entry (server only)."""
import json
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from bag_stock.models import (FinishedStoreStock, PowderHolding,
                              ProductionHolding, SalesGoodsHandover,
                              SalesManagerStock)
from pricing.models import PriceConfig
from production.models import BranReceipt

from .models import (BranCollection, Notification, OpeningBalance,
                     ReverseAcceptanceRequest, RoleAssignment)
from .test_corrections_20261229 import Base, TODAY
from .test_custody_batch import make_user


class WarehouseContractTests(Base):
    def set_price(self, price="8000"):
        PriceConfig.objects.create(
            channel="warehouse", material_type="maize",
            product_size="10kg", price_per_unit=Decimal(price),
            effective_from="2026-01-01", created_by=self.md)

    def make_warehouse(self):
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Contract Warehouse", "state": "Kano"})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]["id"]

    def test_warehouse_crud_roles_and_delivery_rules(self):
        r = self.post("gm1", "/api/v1/warehouses/",
                      {"name": "X", "state": "Y"})
        self.assertIn(r.status_code, (403, 422), r.content)
        wid = self.make_warehouse()
        r = self.get("raw1", "/api/v1/warehouses/")
        self.assertEqual(r.status_code, 200, r.content)
        row = [w for w in r.json()["data"] if w["id"] == wid][0]
        self.assertEqual((row["name"], row["state"], row["active"]),
                         ("Contract Warehouse", "Kano", True))
        r = self.patch("gm1", f"/api/v1/warehouses/{wid}/",
                       {"name": "No"})
        self.assertIn(r.status_code, (403, 404, 405), r.content)
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=100)
        # No price set -> 422.
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid, "material": "maize", "packs": 10,
            "driver_name": "Driver", "driver_phone": "0800"})
        self.assertEqual(r.status_code, 422, r.content)
        self.set_price()
        # Driver required.
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid, "material": "maize", "packs": 10})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid, "material": "maize", "packs": 10,
            "driver_name": "Driver", "driver_phone": "0800"})
        self.assertIn(r.status_code, (200, 201), r.content)
        data = r.json()["data"]
        self.assertEqual(data["warehouse_id"], wid)
        self.assertEqual(Decimal(str(data["unit_price"])),
                         Decimal("8000"))

    def test_warehouse_result_account_return_no_double_count(self):
        self.set_price()
        wid = self.make_warehouse()
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=100)
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid, "material": "maize", "packs": 10,
            "driver_name": "Driver", "driver_phone": "0800"})
        self.assertIn(r.status_code, (200, 201), r.content)
        did = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/warehouse-deliveries/{did}/verify/",
                      {"decision": "verified", "received_quantity": 10,
                       "entry_type": "full"})
        self.assertIn(r.status_code, (200, 201), r.content)
        # Owed 80,000. Pay 16,000 part (labelled full: derived
        # Partial, 2027-01-01).
        r = self.post("gm1", "/api/v1/warehouse-results/", {
            "warehouse_id": wid, "material": "maize",
            "returned_packs": 0, "amount_paid": "16000",
            "payment_type": "full", "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "partial")
        # Return 2 packs + pay full remainder 48,000.
        r = self.post("gm1", "/api/v1/warehouse-results/", {
            "warehouse_id": wid, "material": "maize",
            "returned_packs": 2, "amount_paid": "48000",
            "payment_type": "partial", "method": "transfer"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.get("md1", "/api/v1/warehouse-accounts/")
        self.assertEqual(r.status_code, 200, r.content)
        acct = [a for a in r.json()["data"]["accounts"]
                if a.get("warehouse_id") == wid][0]["by_material"]["maize"]
        self.assertEqual(Decimal(str(acct["received"])), Decimal("10"))
        self.assertEqual(Decimal(str(acct["sold_packs"])), Decimal("8"))
        self.assertEqual(Decimal(str(acct["returned_pending"])),
                         Decimal("2"))
        self.assertEqual(Decimal(str(acct["paid"])), Decimal("64000"))
        # Owe before return acceptance = 80000-64000-0 = 16000.
        self.assertEqual(Decimal(str(acct["owe"])), Decimal("16000"))
        # FG needs-action + accept return.
        r = self.get("fin1", "/api/v1/warehouse-returns/")
        self.assertEqual(r.status_code, 200, r.content)
        ret = r.json()["data"][0]
        before = FinishedStoreStock.objects.get(
            material="maize", pack_size_kg=10).packs
        r = self.post("fin1",
                      f"/api/v1/warehouse-returns/{ret['id']}/accept/",
                      {"packs": 2})
        self.assertEqual(r.status_code, 200, r.content)
        after = FinishedStoreStock.objects.get(
            material="maize", pack_size_kg=10).packs
        self.assertEqual(after, before + 2)
        r = self.get("md1", "/api/v1/warehouse-accounts/")
        acct = [a for a in r.json()["data"]["accounts"]
                if a.get("warehouse_id") == wid][0]["by_material"]["maize"]
        self.assertEqual(Decimal(str(acct["owe"])), Decimal("0"))
        self.assertEqual(Decimal(str(acct["still_hold"])), Decimal("0"))


class LabourCommissionTests(Base):
    def test_labour_accrual_payment_cap_and_staff_cost_rejected(self):
        r = self.post("md1", "/api/v1/labour/rates/",
                      {"labour_per_bag": "500", "cleaner_per_bag": "100"})
        self.assertIn(r.status_code, (200, 201), r.content)
        ProductionHolding.objects.create(
            officer=self.prod, material="maize", bags=10)
        r = self.post("prod1", "/api/v1/milling-records/", {
            "material": "maize", "bags_used": 10, "powder_kg": "830"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.get("md1", "/api/v1/labour/")
        data = r.json()["data"]
        self.assertEqual(Decimal(str(data["total_accrued"])),
                         Decimal("6000"))
        r = self.post("md1", "/api/v1/labour/payments/",
                      {"amount": "7000", "method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("md1", "/api/v1/labour/payments/",
                      {"amount": "2500", "method": "cash",
                       "note": "part"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.get("md1", "/api/v1/labour/")
        self.assertEqual(Decimal(str(r.json()["data"]["remaining"])),
                         Decimal("3500"))
        # Staff cost rejected in costs.
        r = self._call("put", "md1", "/api/v1/cost-rates/",
                       {"staff_cost_per_bag": "10"})
        self.assertEqual(r.status_code, 422, r.content)

    def test_commission_one_percent_per_sm_and_future_price(self):
        r = self.post("md1", "/api/v1/commission/",
                      {"sales_manager_id": self.sm.pk, "percent": "7"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.get("md1", "/api/v1/commission/")
        self.assertEqual(r.status_code, 200, r.content)
        # Future price not effective early.
        PriceConfig.objects.create(
            channel="sales_manager", material_type="maize",
            product_size="10kg", price_per_unit=Decimal("20000"),
            effective_from=TODAY + timedelta(days=30),
            created_by=self.md)
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=10)
        r = self.post("sm1", "/api/v1/reported-sales/", {
            "material": "maize", "packs": 2, "customer_name": "Buyer",
            "payment_status": "full", "amount_paid": "18000",
            "payment_method": "cash"})
        self.assertIn(r.status_code, (200, 201), r.content)
        data = r.json()["data"]
        self.assertEqual(Decimal(str(data["unit_price"])),
                         Decimal("9000"))


class GmBranTests(Base):
    def test_direct_pool_received_only_and_bran_phone(self):
        SalesManagerStock.objects.create(
            officer=self.gm, material="maize", pack_size_kg=10, packs=10)
        r = self.post("gm1", "/api/v1/direct-sales/", {
            "material": "maize", "qty_sold": 2, "buyer_name": "B",
            "amount_paid": "5000", "payment_method": "cash",
            "payment_status": "partial"})
        self.assertIn(r.status_code, (200, 201), r.content)
        custody = self.custody("gm1")
        pools = custody["totals"]["money_sources"]
        self.assertEqual(Decimal(str(pools["direct_sales"]["total"])),
                         Decimal("5000"))
        BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=10,
            received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/", {
            "material": "maize", "customer_name": "C", "bags": 2})
        self.assertEqual(r.status_code, 422, r.content)

    def test_bran_followup_payment_and_reverse_waiting_md(self):
        BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=10,
            received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/", {
            "material": "maize", "customer_name": "C",
            "customer_phone": "0800", "bags": 2,
            "total_amount": "10000"})
        self.assertIn(r.status_code, (200, 201), r.content)
        cid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/", {
            "amount_paid": "4000", "payment_status": "partial",
            "payment_method": "transfer", "confirmed_bags": 2,
            "entry_type": "full"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.post("gm1", f"/api/v1/bran-collections/{cid}/payments/", {
            "amount": "6000", "payment_type": "full",
            "method": "cash"})
        self.assertIn(r.status_code, (200, 201), r.content)
        c = BranCollection.objects.get(pk=cid)
        self.assertEqual(c.amount_paid, Decimal("10000"))
        # Reverse waits for MD.
        r = self.post("gm1",
                      f"/api/v1/bran/collections/{cid}/reverse/",
                      {"reason": "wrong"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["reverse_status"],
                         "waiting_for_md")
        c.refresh_from_db()
        self.assertNotEqual(c.status, "rejected")
        req = ReverseAcceptanceRequest.objects.get(
            resource="bran-collections", record_id=cid)
        r = self.post("md1",
                      f"/api/v1/reverse-acceptance-requests/{req.pk}/approve/",
                      {})
        self.assertEqual(r.status_code, 200, r.content)
        c.refresh_from_db()
        self.assertEqual(c.status, "rejected")


class CoverTests(Base):
    def test_assign_entry_duty_balances_revoke_and_expiry(self):
        # Unassigned cover person.
        r = self.post("md1", "/api/v1/staff/", {
            "username": "cover1", "full_name": "Cover Person",
            "password": "temporary-pass-1"})
        self.assertIn(r.status_code, (200, 201), r.content)
        cover_id = r.json()["data"]["id"]
        # GM holds packs; cover GM.
        SalesManagerStock.objects.create(
            officer=self.gm, material="maize", pack_size_kg=10, packs=5)
        until = (timezone.now() + timedelta(days=2)).isoformat()
        r = self.post("md1", "/api/v1/roles/cover/", {
            "role": "gm", "cover_staff_id": cover_id,
            "reason": "GM away", "until": until})
        self.assertIn(r.status_code, (200, 201), r.content)
        assignment_id = r.json()["data"]["id"]
        self.assertIn("cover", r.json()["data"], r.content)
        self.assertEqual(r.json()["data"]["cover"]["covering_role"],
                         "gm")
        # Cover cannot be MD.
        r = self.post("md1", "/api/v1/roles/cover/", {
            "role": "md", "cover_staff_id": cover_id})
        self.assertEqual(r.status_code, 422, r.content)
        # Entry data in session + home.
        token = self.login("cover1") if False else None
        # Password was MD-set; login with it.
        resp = self.client.post(
            "/api/v1/auth/login/",
            data=json.dumps({"username": "cover1",
                             "password": "temporary-pass-1",
                             "device_id": "dev-cover"}),
            content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.tokens["cover1"] = resp.json()["data"]["access"]
        r = self.get("cover1", "/api/v1/auth/me/")
        self.assertEqual(r.status_code, 200, r.content)
        cover = r.json()["data"]["cover"]
        self.assertEqual(cover["covering_role"], "gm")
        self.assertEqual(cover["covering_role_title"],
                         "General Manager (GM)")
        self.assertTrue(cover["for_user_name"])
        self.assertTrue(cover["until"])
        r = self.get("cover1", "/api/v1/home/?acting_role=gm")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("cover", r.json()["data"], r.content)
        self.assertEqual(r.json()["data"]["cover"]["covering_role"],
                         "gm")
        # Duty in covered role: GM direct sale needs packs (moved).
        r = self.post("cover1", "/api/v1/direct-sales/", {
            "material": "maize", "qty_sold": 1, "buyer_name": "B",
            "amount_paid": "7500", "payment_method": "cash",
            "payment_status": "full"})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertEqual(r.json()["data"].get("covered_role"), "gm")
        from .models import ActAsAttribution
        self.assertTrue(ActAsAttribution.objects.filter(
            actor_id=cover_id, acted_role="gm").exists())
        # Notification to cover for GM duty (bran confirm needed).
        BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=5,
            received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/", {
            "material": "maize", "customer_name": "C",
            "customer_phone": "0800", "bags": 1})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertTrue(Notification.objects.filter(
            user_id=cover_id, kind="bran_confirm_needed").exists())
        self.assertFalse(Notification.objects.filter(
            user_id=self.gm.pk, kind="bran_confirm_needed").exists())
        # Revoke/end cover: access returns to GM, cover loses GM.
        r = self.post("md1",
                      f"/api/v1/roles/cover/{assignment_id}/end/", {})
        self.assertEqual(r.status_code, 200, r.content)
        row = RoleAssignment.objects.get(pk=assignment_id)
        self.assertFalse(row.is_current)
        # Expiry: assign again with past-until via model, then me expires.
        r = self.post("md1", "/api/v1/roles/cover/", {
            "role": "gm", "cover_staff_id": cover_id,
            "until": (timezone.now() + timedelta(days=1)).isoformat()})
        self.assertIn(r.status_code, (200, 201), r.content)
        RoleAssignment.objects.filter(pk=r.json()["data"]["id"]).update(
            cover_until=timezone.now() - timedelta(minutes=1))
        resp = self.client.post(
            "/api/v1/auth/login/",
            data=json.dumps({"username": "cover1",
                             "password": "temporary-pass-1",
                             "device_id": "dev-cover2"}),
            content_type="application/json")
        self.tokens["cover1"] = resp.json()["data"]["access"]
        r = self.get("cover1", "/api/v1/cover/me/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["data"]["is_covering"])


class EntryAndRecordsTests(Base):
    def test_packaging_size_locked_and_explicit_payment(self):
        PowderHolding.objects.create(
            officer=self.prod, material="maize", kg=Decimal("500"))
        r = self.post("prod1", "/api/v1/packaging-records/", {
            "material": "maize", "packs": 2, "pack_size_kg": "5"})
        self.assertEqual(r.status_code, 422, r.content)
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=5)
        r = self.post("sm1", "/api/v1/reported-sales/", {
            "material": "maize", "packs": 1, "customer_name": "B",
            "amount_paid": "9000"})
        self.assertEqual(r.status_code, 422, r.content)

    def test_records_history_csv_pdf_and_fp(self):
        month = TODAY.strftime("%Y-%m")
        r = self.get("md1", f"/api/v1/records-history/?month={month}")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.get(
            "md1", f"/api/v1/records-history/?month={month}&format=csv")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn(b"NGN", r.content)
        r = self.get(
            "md1", f"/api/v1/records-history/?month={month}&format=pdf")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.content.startswith(b"%PDF"))
        r = self.get("md1", "/api/v1/financial-performance/")
        self.assertEqual(r.status_code, 200, r.content)

    def test_notifications_resource_record_and_not_auto_read(self):
        from .notifications import notify_event, resolve_decided_notifications
        rows = notify_event(
            "handover_waiting", actor=self.fin, sender=self.fin,
            receiver=self.sm, reference="api:sales-handovers:999",
            payload={})
        self.assertTrue(rows)
        self.assertEqual(rows[0].payload["resource"], "sales-handovers")
        self.assertEqual(rows[0].payload["record_id"], 999)
        self.assertEqual(resolve_decided_notifications(self.sm.pk), 0)
        rows[0].refresh_from_db()
        self.assertFalse(rows[0].is_read)

    def test_suspend_holder_blocked_add_staff_no_role(self):
        r = self.post("md1", f"/api/v1/staff/{self.gm.pk}/suspend/", {})
        self.assertEqual(r.status_code, 409, r.content)
        r = self.post("md1", "/api/v1/staff/", {
            "username": "pool1", "full_name": "Pool",
            "password": "temporary-pass-1"})
        self.assertIn(r.status_code, (200, 201), r.content)
        pool_id = r.json()["data"]["id"]
        r = self.post("md1", f"/api/v1/staff/{pool_id}/dismiss/", {})
        self.assertIn(r.status_code, (200, 201), r.content)
