"""Stage 2: protect stock and money (owner 2026-12-26)."""
import json
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from api_v1.models import OpeningBalance, RecordCorrection
from bag_stock.models import (BagPosition, CleaningJob,
                              FinishedProductionStock, FinishedStoreStock,
                              ProductionHolding, PowderHolding,
                              SalesManagerStock)
from commerce.models import MoneyHandover, ReportedSale
from finished_store.models import Warehouse
from pricing.models import PriceConfig
from sales.models import SalesDistributionRecord, SalesPerson

PW = "DemoPass123!"


def make_user(username, role):
    mapping = {"md": ("md", None), "gm": ("manager", None),
               "raw_store": ("store_officer", "raw"),
               "finished_store": ("store_officer", "finished"),
               "production": ("production_officer", None),
               "sales_manager": ("sales_manager", None)}
    r, st = mapping[role]
    u = User(username=username, full_name=username.title(), role=r,
             store_type=st, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class Stage2Tests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}
        for _m in ("maize", "wheat"):
            PriceConfig.objects.create(
                channel="sales_manager", material_type=_m,
                product_size="10kg", price_per_unit=Decimal("9000"),
                effective_from="2020-01-01", created_by=self.md)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def post(self, who, path, body=None, **kw):
        return self.client.post(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}", **kw)

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def patch(self, who, path, body=None):
        return self.client.patch(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def opening(self, staff, balance_type, quantity, material="maize"):
        r = self.post("md1", "/api/v1/opening-balances/",
                      {"staff_id": staff.pk, "balance_type": balance_type,
                       "material": material, "quantity": quantity,
                       "password": PW})
        self.assertEqual(r.status_code, 201, r.content)
        return r

    # ------------------------------------------------ opening balances --
    def test_opening_balance_md_signed_sets_baseline(self):
        r = self.post("gm1", "/api/v1/opening-balances/",
                      {"staff_id": self.sm.pk, "balance_type": "packs",
                       "material": "maize", "quantity": 10,
                       "password": PW})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/opening-balances/",
                      {"staff_id": self.sm.pk, "balance_type": "packs",
                       "material": "maize", "quantity": 10})
        self.assertEqual(r.status_code, 201, r.content)  # signing removed
        self.opening(self.sm, "packs", 10)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 10)
        self.assertTrue(OpeningBalance.objects.exists())
        # Re-set absolute, not add.
        self.opening(self.sm, "packs", 4)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 4)
        lst = self.get("md1", "/api/v1/opening-balances/")
        self.assertEqual(lst.status_code, 200, lst.content)

    # ------------------------------------------------ raw / cleaning --
    def test_raw_receipt_and_cleaning_custody_history(self):
        r = self.post("raw1", "/api/v1/raw-receipts/",
                      {"material_type": "maize", "supplier": "S1",
                       "num_bags": 30})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="raw_store").bags, 30)
        # Over-stock cleaning blocked.
        r = self.post("raw1", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": "C1",
                       "issued_bags": 999})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "insufficient_balance")
        self.assertEqual(r.json()["fields"]["held"], ["30"])
        r = self.post("raw1", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": "C1",
                       "issued_bags": 20})
        self.assertEqual(r.status_code, 201, r.content)
        jid = r.json()["data"]["id"]
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="raw_store").bags, 10)
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="cleaning").bags, 20)
        # Zero return blocked.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 0, "input_bags_accounted": 0})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 18, "input_bags_accounted": 20,
                       "is_final": True, "shortage_confirmed": True,
                       "shortage_reason": "2 bags torn"})
        self.assertEqual(r.status_code, 201, r.content)
        # Shortage bags leave cleaning stock; never phantom.
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="cleaning").bags, 0)
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="clean_store").bags, 18)
        # Closed job return blocked.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 1, "input_bags_accounted": 1})
        self.assertIn(r.status_code, (409, 422), r.content)
        # History explains balances.
        cust = self.get("raw1", "/api/v1/custody/me/").json()["data"]
        kinds = [h["kind"] for h in cust["history"]]
        self.assertIn("raw_receipt", kinds)
        self.assertIn("cleaning_sent", kinds)
        self.assertIn("cleaning_return", kinds)

    def test_production_send_reserves_pending(self):
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=15)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10, "weight_kg": "900"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["fields"]["held"], ["5"])

    # ------------------------------------------------ production --
    def test_milling_packaging_finished_blocks(self):
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=5)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 20,
                       "powder_kg": "1660"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "insufficient_balance")
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 5,
                       "powder_kg": "415"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 9999,
                       "powder_used_kg": "99990"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 40,
                       "powder_used_kg": "400"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "packs": 999})
        self.assertEqual(r.status_code, 422, r.content)

    # ------------------------------------------------ finished / SM --
    def test_finished_and_sm_blocks_and_debits(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=10)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 999,
                       "recipient_id": self.sm.pk})
        self.assertEqual(r.status_code, 422, r.content)
        wh = Warehouse.objects.create(name="W1", state="Kano")
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"material_type": "maize", "quantity": 999,
                       "warehouse_id": wh.pk, "driver_name": "D",
                       "driver_phone": "080", "state": "Kano",
                       "supply_to": "R", "supply_to_phone": "081"})
        self.assertEqual(r.status_code, 422, r.content)
        # SM sale beyond holding blocked; opening then sale debits.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 2,
                       "pack_size_kg": "10",
                       "unit_price": "9000", "buyer": "B"})
        self.assertEqual(r.status_code, 422, r.content)
        self.opening(self.sm, "packs", 10)
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 2,
                       "pack_size_kg": "10",
                       "unit_price": "9000", "buyer": "B"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 8)

    def test_team_give_result_no_double_count_returns_add_back(self):
        # Team result stamps the MD sales-manager price (2026-12-27).
        PriceConfig.objects.create(
            channel="sales_manager", material_type="maize",
            product_size="10kg", price_per_unit=Decimal("9000"),
            effective_from="2026-01-01", created_by=self.md)
        self.opening(self.sm, "packs", 10)
        person = SalesPerson.objects.create(
            name="Team One", phone="080", channel="promoter",
            created_by=self.sm)
        r = self.post("sm1", "/api/v1/distributions/",
                      {"sales_person_id": person.pk,
                       "material_type": "maize", "qty_given": 999})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("sm1", "/api/v1/distributions/",
                      {"sales_person_id": person.pk,
                       "material_type": "maize", "qty_given": 4})
        self.assertEqual(r.status_code, 201, r.content)
        dist_id = r.json()["data"]["id"]
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 6)
        # Result beyond team holding blocked.
        r = self.post("sm1", f"/api/v1/distributions/{dist_id}/results/",
                      {"sales_person_id": person.pk,
                       "material_type": "maize", "qty_sold": 99,
                       "qty_returned": 0})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("sm1", f"/api/v1/distributions/{dist_id}/results/",
                      {"sales_person_id": person.pk,
                       "material_type": "maize", "qty_sold": 3,
                       "payment_status": "full",
                       "qty_returned": 1})
        self.assertEqual(r.status_code, 201, r.content)
        # Sold not debited twice; returned 1 adds back: 6 + 1 = 7.
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 7)

    # ------------------------------------------------ GM / money --
    def test_direct_sale_and_money_blocks(self):
        PriceConfig.objects.create(channel="company",
                                   material_type="maize",
                                   product_size="10kg",
                                   price_per_unit=Decimal("7500"),
                                   effective_from="2026-01-01",
                                   created_by=self.md)
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 50,
                       "buyer_name": "Cust", "amount_paid": "375000",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        self.opening(self.gm, "packs", 10)
        self.opening(self.gm, "money", 8100, material="")
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"amount": "999999", "method": "cash", "source": "direct_sales"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "insufficient_balance")
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"amount": "8100", "method": "transfer", "source": "direct_sales"})
        self.assertEqual(r.status_code, 201, r.content)
        # Pending reserves: second send of same money blocked.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"amount": "8100", "method": "transfer",
                       "source": "direct_sales",
                       "reference": "second"})
        self.assertEqual(r.status_code, 422, r.content)

    def test_bran_collect_block_and_opening(self):
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "C",
                       "customer_phone": "080", "bags": 999})
        self.assertEqual(r.status_code, 422, r.content)
        self.opening(self.raw, "bran_bags", 20)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "C",
                       "customer_phone": "080", "bags": 6})
        self.assertEqual(r.status_code, 201, r.content)

    # ------------------------------------------------ prices / dedupe --
    def test_zero_negative_price_quantity_refused(self):
        for price in ("0", "-500"):
            r = self.post("md1", "/api/v1/prices/",
                          {"channel": "company", "material_type": "maize",
                           "product_size": "10kg",
                           "price_per_unit": price})
            self.assertEqual(r.status_code, 422, r.content)
        r = self.post("raw1", "/api/v1/raw-receipts/",
                      {"material_type": "maize", "supplier": "S",
                       "num_bags": 0})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("raw1", "/api/v1/raw-receipts/",
                      {"material_type": "maize", "supplier": "S",
                       "num_bags": -3})
        self.assertEqual(r.status_code, 422, r.content)

    def test_double_tap_dedupe_and_idempotency_key(self):
        body = {"material_type": "maize", "supplier": "S1", "num_bags": 5}
        r1 = self.post("raw1", "/api/v1/raw-receipts/", body)
        r2 = self.post("raw1", "/api/v1/raw-receipts/", body)
        self.assertEqual(r1.status_code, 201, r1.content)
        self.assertEqual(r2.status_code, 201, r2.content)
        self.assertEqual(r1.json()["data"]["id"], r2.json()["data"]["id"])
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="raw_store").bags, 5)
        # Different payload is a new record.
        r3 = self.post("raw1", "/api/v1/raw-receipts/",
                       {"material_type": "maize", "supplier": "S1",
                        "num_bags": 6})
        self.assertNotEqual(r3.json()["data"]["id"],
                            r1.json()["data"]["id"])

    # ------------------------------------------------ corrections --
    def _correction(self, who, resource, record_id, fields):
        r = self.post(who, "/api/v1/record-corrections/",
                      {"resource": resource, "record_id": record_id,
                       "requested_change": "fix figure",
                       "reason": "Wrong figure entered",
                       "proposed_fields": fields,
                       "discussed_with_receiver": True})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        return self.patch(who, f"/api/v1/record-corrections/{cid}/apply/",
                          {"fields": fields})

    def test_corrections_raw_sale_fin_recalculate(self):
        # Raw receipt correction works and adjusts raw balance.
        r = self.post("raw1", "/api/v1/raw-receipts/",
                      {"material_type": "maize", "supplier": "S",
                       "num_bags": 30})
        rid = r.json()["data"]["id"]
        r = self._correction("raw1", "raw-receipts", rid, {"num_bags": 25})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["old_values"]["num_bags"], "30")
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="raw_store").bags, 25)
        # Sale correction recalculates total/commission/expected + stock.
        self.opening(self.sm, "packs", 10)
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 2,
                       "pack_size_kg": "10",
                       "unit_price": "9000", "buyer": "B"})
        sid = r.json()["data"]["id"]
        r = self._correction("sm1", "reported-sales", sid, {"packs": 1})
        self.assertEqual(r.status_code, 200, r.content)
        sale = ReportedSale.objects.get(pk=sid)
        self.assertEqual(sale.total, Decimal("9000.00"))
        self.assertEqual(sale.expected_company_amount,
                         sale.total - sale.commission_amount)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 9)
        # FIN correction below received: plain, adjusts store stock.
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=0)
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=30)
        from bag_stock.models import FinishedHandover
        h = FinishedHandover.objects.create(
            date="2026-12-26", material="maize", pack_size_kg=10, packs=30,
            received_packs=30, status="accepted",
            sent_by=self.prod, recipient=self.fin)
        r = self._correction("fin1", "finished-handovers", h.pk,
                             {"packs": 29})
        self.assertEqual(r.status_code, 200, r.content)
        h.refresh_from_db()
        self.assertEqual((h.packs, h.received_packs), (29, 29))
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 29)
        self.assertNotIn("fg_handover", r.content.decode())
