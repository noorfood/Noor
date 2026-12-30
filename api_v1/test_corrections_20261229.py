"""Sarah corrections 2026-12-29 (server enforcement).

Items: 1 one balance truth; 11-15 Available/Pending + part-accept +
GM source choice + needs-action; 16-19 entry/partial/full/shortage;
20-24 sales; 25-32 corrections; 33 weekday report; plus an E2E role
workflow procurement -> MD with matching figures.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bag_stock.models import (BagPosition, FinishedHandover,
                              FinishedProductionStock, FinishedStoreStock,
                              PowderHolding, ProductionHolding,
                              ProductionTransfer, SalesGoodsHandover,
                              SalesManagerStock)
from commerce.models import MoneyHandover, ReportedSale
from pricing.models import CommissionConfig, PriceConfig
from production.models import BranReceipt

from .models import BranCollection, Notification, RecordCorrection
from .test_custody_batch import PW, make_user

TODAY = timezone.localdate()


class Base(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}
        for channel, mat, price in (
                ("sales_manager", "maize", "9000"),
                ("sales_manager", "wheat", "10000"),
                ("company", "maize", "7500"),
                ("company", "wheat", "8000")):
            PriceConfig.objects.create(
                channel=channel, material_type=mat, product_size="10kg",
                price_per_unit=Decimal(price),
                effective_from="2026-01-01", created_by=self.md)
        for mat, pct in (("maize", "10"), ("wheat", "5")):
            CommissionConfig.objects.create(
                channel="sales_team", material_type=mat,
                product_size="10kg", commission_pct=Decimal(pct),
                effective_from="2026-01-01", created_by=self.md)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def _call(self, method, who, path, body=None):
        return getattr(self.client, method)(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def post(self, who, path, body=None):
        return self._call("post", who, path, body)

    def patch(self, who, path, body=None):
        return self._call("patch", who, path, body)

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def custody(self, who):
        r = self.get(who, "/api/v1/custody/me/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def balance(self, who, key, material=None):
        rows = [b for b in self.custody(who)["balances"]
                if b["key"] == key
                and (material is None or b["material"] == material)]
        self.assertEqual(len(rows), 1, (key, material, rows))
        return rows[0]

    def assertBalanceShape(self, row):
        for field in ("key", "label", "material", "unit",
                      "available", "pending", "total"):
            self.assertIn(field, row)
        if row["total"] is not None:
            self.assertEqual(
                Decimal(str(row["available"]))
                + Decimal(str(row["pending"])),
                Decimal(str(row["total"])), row)


class BalanceTruthTests(Base):
    """Item 1: one balance truth everywhere."""

    def seed_factory(self):
        BagPosition.objects.create(material="maize",
                                   location="raw_store", bags=30)
        BagPosition.objects.create(material="wheat",
                                   location="raw_store", bags=12)
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=20)
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=6)
        PowderHolding.objects.create(officer=self.prod, material="maize",
                                     kg=Decimal("415"))
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=9)
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=14)
        FinishedStoreStock.objects.create(material="wheat",
                                          pack_size_kg=10, packs=7)
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=11)
        BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=20,
            received_by=self.raw)

    def test_same_balances_custody_stock_dashboard_hero_bran(self):
        self.seed_factory()
        # Production flour/packs from custody tables.
        flour = self.balance("prod1", "milled_flour", "maize")
        self.assertBalanceShape(flour)
        self.assertEqual(Decimal(str(flour["total"])), Decimal("415"))
        packs = self.balance("prod1", "packs_in_hand", "maize")
        self.assertEqual(packs["total"], 9)
        # Bran: one balance, unit bags, maize/wheat separate.
        bran = self.balance("raw1", "bran_bags", "maize")
        self.assertEqual((bran["unit"], bran["total"]), ("bags", 20))
        self.assertEqual(self.balance("raw1", "bran_bags", "wheat")["total"],
                         0)
        # Stock endpoint agrees.
        r = self.get("md1", "/api/v1/stock/general-manager/")
        self.assertEqual(r.status_code, 200, r.content)
        stock = r.json()["data"]
        figures = stock.get("figures") or stock
        self.assertEqual(figures["bran"]["total"], "20.00")
        self.assertEqual(figures["production"]["powder_balance_kg"],
                         "415.00")
        self.assertEqual(figures["production"]["finished_balance_packs"],
                         "9.00")
        locations = {(x["key"], x["material"]): x
                     for x in figures["stock_by_location"]}
        self.assertEqual(Decimal(str(
            locations[("milled_flour", "maize")]["total"])),
            Decimal("415"))
        self.assertEqual(locations[("bran_bags", "maize")]["total"], 20)
        self.assertEqual(locations[("raw_store_bags", "wheat")]["total"],
                         12)
        # Dashboard + hero chain agree; real zeros, never dashes.
        r = self.get("md1", "/api/v1/dashboards/md/")
        self.assertEqual(r.status_code, 200, r.content)
        dash = r.json()["data"]
        dash_fig = dash.get("figures") or dash
        chain = {x["stage"]: x for x in dash_fig["hero_chain"]}
        self.assertEqual(chain["mill"]["total"], "415.00")
        self.assertEqual(chain["pack"]["total"], "9.00")
        self.assertEqual(chain["bran"]["total"], "20.00")
        self.assertEqual(chain["finished"]["total"], "21.00")
        self.assertNotIn("-", json.dumps(chain).replace(
            "closed_with_shortage", ""))
        # Bran endpoint agrees.
        r = self.get("raw1", "/api/v1/bran/")
        self.assertEqual(r.status_code, 200, r.content)
        bran_fig = r.json()["data"]["figures"]
        self.assertEqual(bran_fig["bran_in_store"], 20)
        self.assertEqual(bran_fig["balances"][1]["unit"], "bags")

    def test_unknown_flour_is_not_zero(self):
        PowderHolding.objects.create(officer=self.prod, material="wheat",
                                     kg=None)
        row = self.balance("prod1", "milled_flour", "wheat")
        self.assertIsNone(row["total"])
        self.assertTrue(row.get("unknown"))

    def test_milling_absurd_flour_rejected(self):
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=5)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 5,
                       "powder_kg": "800000"})
        self.assertEqual(r.status_code, 422, r.content)
        # Within sanity cap (bags x 100kg) accepted.
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 5,
                       "powder_kg": "415"})
        self.assertEqual(r.status_code, 201, r.content)

    def test_no_phantom_accept_without_sender_stock(self):
        # Handover created directly with no sender stock: accept must
        # refuse, not credit the receiver from nothing.
        h = ProductionTransfer.objects.create(
            date=TODAY, material="maize", bags=10, sent_by=self.raw,
            recipient=self.prod, status="pending")
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{h.pk}/accept/", {})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertFalse(ProductionHolding.objects.filter(
            officer=self.prod, material="maize", bags__gt=0).exists())


class AvailablePendingTests(Base):
    """Items 11-15."""

    def test_send_reserves_part_accept_reject_frees(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=20)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": self.prod.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        row = self.balance("raw1", "clean_store_bags", "maize")
        self.assertEqual((row["available"], row["pending"], row["total"]),
                         (10, 10, 20))
        # Receiver not credited before accept.
        self.assertEqual(
            self.balance("prod1", "clean_bags_in_hand", "maize")["total"], 0)
        # Cannot send more than Available.
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 11,
                       "recipient": self.prod.pk})
        self.assertEqual(r.status_code, 422, r.content)
        # Part-accept moves only the part; remainder stays Pending.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 4, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "partial")
        row = self.balance("raw1", "clean_store_bags", "maize")
        self.assertEqual((row["available"], row["pending"], row["total"]),
                         (10, 6, 16))
        self.assertEqual(
            self.balance("prod1", "clean_bags_in_hand", "maize")["total"], 4)
        # Accept rest.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 6, "entry_type": "full"})
        self.assertEqual(r.status_code, 200, r.content)
        row = self.balance("raw1", "clean_store_bags", "maize")
        self.assertEqual((row["available"], row["pending"], row["total"]),
                         (10, 0, 10))

    def test_rejection_requires_reason_and_frees_reservation(self):
        BagPosition.objects.create(material="wheat",
                                   location="clean_store", bags=8)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "wheat", "bags": 8,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/reject/", {})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/reject/",
                      {"reason": "Wet bags"})
        self.assertEqual(r.status_code, 200, r.content)
        # Sarah 2026-12-30: rejected stays Pending with the sender
        # until Confirm return frees it to Available.
        row = self.balance("raw1", "clean_store_bags", "wheat")
        self.assertEqual((row["available"], row["pending"]), (0, 8))
        r = self.post("raw1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"bags": 8})
        self.assertEqual(r.status_code, 200, r.content)
        row = self.balance("raw1", "clean_store_bags", "wheat")
        self.assertEqual((row["available"], row["pending"]), (8, 0))

    def test_part_accept_sales_warehouse_bran_money_finished(self):
        # Finished handover part-accept.
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=10)
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 10, "recipient": self.fin.pk})
        self.assertEqual(r.status_code, 201, r.content)
        fid = r.json()["data"]["id"]
        r = self.post("fin1", f"/api/v1/finished-handovers/{fid}/accept/",
                      {"received_packs": 6, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 6)
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod, material="maize").packs, 4)
        # Sales handover part-accept.
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 6, "recipient": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        sid = r.json()["data"]["id"]
        r = self.post("sm1", f"/api/v1/sales-handovers/{sid}/accept/",
                      {"received_packs": 2, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 2)
        # Warehouse part-verify (extra store packs so Available > 0;
        # 4 of the store packs are Pending to the SM).
        _store = FinishedStoreStock.objects.get(material="maize")
        _store.packs += 4; _store.save(update_fields=["packs"])
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Kano depot", "state": "Kano"})
        _wid = r.json()["data"]["id"]
        self._call("put", "md1", "/api/v1/warehouse-prices/",
                   {"maize_price": "8000", "wheat_price": "8500"})
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"warehouse_id": _wid,
                       "warehouse_name": "Kano depot", "state": "Kano",
                       "delivery_name": "Supply", "supply_to": "Receiver",
                       "supply_to_phone": "0800", "driver_name": "Driver",
                       "driver_phone": "0801", "quantity": 2,
                       "material": "maize"})
        self.assertEqual(r.status_code, 201, r.content)
        wid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/warehouse-deliveries/{wid}/verify/",
                      {"received_quantity": 1, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "partial")
        # Bran part-confirm.
        BranReceipt.objects.create(date=TODAY, material_type="maize",
                                   qty_sacks=20, received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Buyer",
                       "customer_phone": "0800", "bags": 10})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"confirmed_bags": 4, "entry_type": "partial",
                       "amount_paid": "4000", "total_amount": "10000",
                       "payment_status": "partial",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "partial")
        bran = self.balance("raw1", "bran_bags", "maize")
        self.assertEqual((bran["available"], bran["pending"],
                          bran["total"]), (10, 6, 16))
        # Money part-receipt.
        SalesManagerStock.objects.create(officer=self.sm, material="wheat",
                                         pack_size_kg=10, packs=5)
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "wheat", "packs": 1,
                       "customer_name": "Adaeze"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "9500"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "4000", "entry_type": "partial"})
        self.assertEqual(r.status_code, 201, r.content)
        money = self.balance("sm1", "money_in_hand")
        self.assertEqual(Decimal(str(money["pending"])),
                         Decimal("5500"))

    def test_gm_send_to_md_source_choice_and_cap(self):
        # GM direct sale money + SM money are separate pools.
        SalesManagerStock.objects.create(officer=self.gm, material="maize",
                                         pack_size_kg=10, packs=4)
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 2,
                       "buyer_name": "Direct Buyer",
                       "amount_paid": "15000", "payment_method": "cash",
                       "payment_status": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=3)
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 1,
                       "customer_name": "Adaeze"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "8100", "entry_type": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        totals = self.custody("gm1")["totals"]
        self.assertEqual(Decimal(str(totals["direct_sales_money"])),
                         Decimal("15000"))
        self.assertEqual(Decimal(str(totals["sales_managers_money"])),
                         Decimal("8100"))
        sources = {s["key"]: s for s in totals["send_to_md_sources"]}
        self.assertEqual(Decimal(str(sources["direct_sales"]["available"])),
                         Decimal("15000"))
        self.assertEqual(
            Decimal(str(sources["sales_manager_money"]["available"])),
            Decimal("8100"))
        # No source -> refused with balances shown.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "1000"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("direct_sales_balance", r.json()["fields"])
        # Over the chosen source -> refused even though total covers it.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "16000",
                       "source": "direct_sales"})
        self.assertEqual(r.status_code, 422, r.content)
        # Within source -> pending reserves that pool only.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "15000",
                       "source": "direct_sales"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["source"], "direct_sales")
        totals = self.custody("gm1")["totals"]
        sources = {s["key"]: s for s in totals["send_to_md_sources"]}
        self.assertEqual(Decimal(str(sources["direct_sales"]["available"])),
                         Decimal("0"))
        self.assertEqual(Decimal(str(sources["direct_sales"]["pending"])),
                         Decimal("15000"))
        self.assertEqual(
            Decimal(str(sources["sales_manager_money"]["available"])),
            Decimal("8100"))

    def test_needs_action_only_next_actor(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=10)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        r = self.get("prod1", "/api/v1/needs-action/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["data"]["incoming"]
        mine = [x for x in rows if x["id"] == hid]
        self.assertEqual(len(mine), 1)
        for field in ("receipt_number", "sender_name", "material",
                      "quantity"):
            self.assertIn(field, mine[0])
        self.assertEqual(mine[0]["quantity"], 10)
        # Sender does not see it as needs-action.
        r = self.get("raw1", "/api/v1/needs-action/")
        self.assertNotIn(hid, [x["id"] for x in
                               r.json()["data"]["incoming"]])
        # Decided items excluded.
        self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                  {"received_bags": 10, "entry_type": "full"})
        r = self.get("prod1", "/api/v1/needs-action/")
        self.assertNotIn(hid, [x["id"] for x in
                               r.json()["data"]["incoming"]])


class EntryShortageTests(Base):
    """Items 16-19."""

    def _handover(self, bags=10):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=bags)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": bags,
                       "recipient": self.prod.pk})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]["id"]

    def test_partial_full_exact_messages_and_over_remaining(self):
        hid = self._handover()
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 10, "entry_type": "partial"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is full, not partial.", r.json()["message"])
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 9, "entry_type": "full"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is partial, not full.", r.json()["message"])
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 11, "entry_type": "full"})
        self.assertEqual(r.status_code, 422, r.content)
        # Still open, nothing moved.
        self.assertEqual(
            self.balance("prod1", "clean_bags_in_hand", "maize")["total"], 0)

    def test_shortage_close_records_and_notifies_md(self):
        hid = self._handover()
        # Without confirmation remainder stays pending/open.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 8, "entry_type": "full"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 8, "entry_type": "full",
                       "shortage_confirmed": True,
                       "shortage_reason": "2 bags torn"})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["status"], "shortage_waiting_md")
        self.assertEqual(data["status_label"], "Shortage: waiting for MD")
        self.assertEqual(data["shortage_qty"], 2)
        self.assertTrue(data["shortage_by_name"])
        # Missing bags never added to stock: sender 10 -> 0 total
        # (8 accepted + 2 shortage), receiver holds 8.
        row = self.balance("raw1", "clean_store_bags", "maize")
        self.assertEqual((row["available"], row["pending"], row["total"]),
                         (0, 0, 0))
        self.assertEqual(
            self.balance("prod1", "clean_bags_in_hand", "maize")["total"], 8)
        self.assertTrue(Notification.objects.filter(
            user_id=self.md.pk).exists())

    def test_money_shortage_refused_and_whole_numbers(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=3)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "8000", "entry_type": "full",
                       "shortage_confirmed": True})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("not money", r.json()["message"])
        # Decimal packs / negative money refused.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": "1.5",
                       "customer_name": "Adaeze"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "-5"})
        self.assertEqual(r.status_code, 422, r.content)
        # Decimal money is fine.
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "8100.50", "entry_type": "full"})
        self.assertEqual(r.status_code, 422, r.content)  # over remaining


class SalesTests(Base):
    """Items 20-24."""

    def test_gm_direct_md_price_expected_total_full_equals(self):
        SalesManagerStock.objects.create(officer=self.gm, material="maize",
                                         pack_size_kg=10, packs=5)
        # Client price ignored; MD price 7500 stamps. Full below
        # expected total refused with exact message.
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 2,
                       "buyer_name": "Buyer", "unit_price": "1",
                       "amount_paid": "10000", "payment_method": "cash",
                       "payment_status": "full"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is partial, not full.", r.json()["message"])
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 2,
                       "buyer_name": "Buyer", "unit_price": "1",
                       "amount_paid": "15000", "payment_method": "cash",
                       "payment_status": "partial"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is full, not partial.", r.json()["message"])
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 2,
                       "buyer_name": "Buyer", "unit_price": "1",
                       "amount_paid": "15000", "payment_method": "cash",
                       "payment_status": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(Decimal(str(data["expected_total"])),
                         Decimal("15000"))
        self.assertEqual(Decimal(str(data["unit_price"])),
                         Decimal("7500"))

    def test_sm_sale_typed_customer_required_phone_optional(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=5)
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 1})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("customer_name", r.json()["fields"])
        # customer_id is not required and does not substitute for name.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 1,
                       "customer_id": 999})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 2,
                       "customer_name": "Adaeze Okafor"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["customer_name"], "Adaeze Okafor")
        self.assertEqual(Decimal(str(data["expected_total"])),
                         Decimal("18000"))
        # SM figures: gross sold, cash to send (expected company
        # money), commission retained, owes distinct.
        totals = self.custody("sm1")["totals"]
        self.assertEqual(Decimal(str(totals["gross_sold_money"])),
                         Decimal("18000"))
        self.assertEqual(Decimal(str(totals["cash_to_send"])),
                         Decimal("16200"))
        self.assertEqual(Decimal(str(totals["commission_retained"])),
                         Decimal("1800"))
        # Sold does not fall to zero after GM accepts the money.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "16200"})
        mid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                  {"amount": "16200", "entry_type": "full"})
        totals = self.custody("sm1")["totals"]
        self.assertEqual(Decimal(str(totals["gross_sold_money"])),
                         Decimal("18000"))
        self.assertEqual(Decimal(str(totals["cash_to_send"])),
                         Decimal("0"))

    def test_team_locked_holdings_cap_and_returns_to_sm(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=10)
        SalesManagerStock.objects.create(officer=self.sm, material="wheat",
                                         pack_size_kg=10, packs=10)
        r = self.post("sm1", "/api/v1/team-members/",
                      {"name": "Team One", "channel": "promoter",
                       "phone": "080"})
        member_id = r.json()["data"]["id"]
        r = self.post("sm1", "/api/v1/distributions/",
                      {"sales_person_id": member_id,
                       "material_type": "maize", "qty_given": 4})
        self.assertEqual(r.status_code, 201, r.content)
        dist_id = r.json()["data"]["id"]
        r = self.post("sm1", "/api/v1/distributions/",
                      {"sales_person_id": member_id,
                       "material_type": "wheat", "qty_given": 3})
        self.assertEqual(r.status_code, 201, r.content)
        # Sold + returned over locked maize holdings refused.
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": member_id, "material": "maize",
                       "distribution_id": dist_id, "qty_sold": 3,
                       "qty_returned": 2, "payment_status": "full",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 422, r.content)
        # Within holdings: returns go back to SM Available.
        before = SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": member_id, "material": "maize",
                       "distribution_id": dist_id, "qty_sold": 3,
                       "qty_returned": 1, "payment_status": "full",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        after = SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs
        self.assertEqual(after, before + 1)
        # Wheat holdings untouched by the maize result.
        r = self.get("sm1", f"/api/v1/team-members/{member_id}/goods/")
        self.assertEqual(r.json()["data"]["goods_in_hand"]["wheat"], 3)
        self.assertEqual(r.json()["data"]["goods_in_hand"]["maize"], 0)


class CorrectionTests(Base):
    """Items 25-32."""

    def _accepted_handover(self, bags=10):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=bags)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": bags,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                  {"received_bags": bags, "entry_type": "full"})
        return hid

    def test_pre_acceptance_sender_edit_receiver_sees_latest(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=20)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        # Receiver cannot edit; sender can, within Available.
        r = self.patch("prod1",
                       f"/api/v1/production-handovers/{hid}/edit/",
                       {"bags": 8})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.patch("raw1",
                       f"/api/v1/production-handovers/{hid}/edit/",
                       {"bags": 25})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.patch("raw1",
                       f"/api/v1/production-handovers/{hid}/edit/",
                       {"bags": 8, "version": 1})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["bags"], 8)
        self.assertEqual(r.json()["data"]["version"], 2)
        # Receiver sees latest figure in needs-action.
        rows = self.get("prod1", "/api/v1/needs-action/").json(
        )["data"]["incoming"]
        self.assertEqual([x for x in rows if x["id"] == hid][0]
                         ["quantity"], 8)
        # After acceptance direct edit is refused.
        self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                  {"received_bags": 8, "entry_type": "full"})
        r = self.patch("raw1",
                       f"/api/v1/production-handovers/{hid}/edit/",
                       {"bags": 7})
        self.assertIn(r.status_code, (403, 409, 422), r.content)

    def test_post_acceptance_correction_full_flow(self):
        hid = self._accepted_handover(10)
        # Reason + correct figure + discussed tick all required.
        for body in (
                {"resource": "production-handovers", "record_id": hid,
                 "requested_change": "Bags were 8",
                 "proposed_fields": {"bags": 8},
                 "discussed_with_receiver": True},
                {"resource": "production-handovers", "record_id": hid,
                 "requested_change": "Bags were 8", "reason": "Miscount",
                 "discussed_with_receiver": True},
                {"resource": "production-handovers", "record_id": hid,
                 "requested_change": "Bags were 8", "reason": "Miscount",
                 "proposed_fields": {"bags": 8}}):
            r = self.post("raw1", "/api/v1/record-corrections/", body)
            self.assertEqual(r.status_code, 422, r.content)
        r = self.post("raw1", "/api/v1/record-corrections/",
                      {"resource": "production-handovers",
                       "record_id": hid,
                       "requested_change": "Bags were 8",
                       "reason": "Miscount",
                       "proposed_fields": {"bags": 8},
                       "discussed_with_receiver": True})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        data = r.json()["data"]
        self.assertEqual(data["old_values"], {"bags": "10"})
        self.assertEqual(data["other_party_id"], self.prod.pk)
        self.assertIn("used_onward", data)
        # Duplicate open blocked; record unchanged until MD.
        r = self.post("prod1", "/api/v1/record-corrections/",
                      {"resource": "production-handovers",
                       "record_id": hid,
                       "requested_change": "Bags were 9",
                       "reason": "Recount",
                       "proposed_fields": {"bags": 9},
                       "discussed_with_receiver": True})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(ProductionTransfer.objects.get(pk=hid).bags, 10)
        # Other party notified on request.
        self.assertTrue(Notification.objects.filter(
            user_id=self.prod.pk,
            kind="correction_requested").exists())
        r = self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(Notification.objects.filter(
            user_id=self.prod.pk,
            kind="correction_decided").exists())
        # Apply bound to approved figure.
        r = self.patch("raw1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"bags": 7}})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.patch("raw1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"bags": 8}})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["old_values"], {"bags": "10"})
        self.assertEqual(data["new_values"]["bags"], "8")
        self.assertEqual(data["reason"], "Miscount")
        self.assertTrue(data["decided_by_name"])
        # Stock actually moved: receiver 10 -> 8, sender back +2.
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 8)
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="clean_store").bags, 2)
        self.assertTrue(Notification.objects.filter(
            user_id=self.prod.pk,
            kind="correction_applied").exists())

    def test_receiver_reverse_acceptance_returns_goods(self):
        hid = self._accepted_handover(10)
        r = self.post("raw1", "/api/v1/record-corrections/",
                      {"resource": "production-handovers",
                       "record_id": hid,
                       "requested_change": "Wrong bags",
                       "reason": "Miscount",
                       "proposed_fields": {"bags": 8},
                       "discussed_with_receiver": True})
        cid = r.json()["data"]["id"]
        r = self.post("prod1",
                      f"/api/v1/record-corrections/{cid}/receiver-stance/",
                      {"stance": "reverse",
                       "reason": "Returning all bags"})
        self.assertEqual(r.status_code, 200, r.content)
        # Reverse waits for MD: nothing moves yet.
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 10)
        r = self.get("md1", "/api/v1/reverse-acceptance-requests/")
        req = r.json()["data"][0]
        r = self.post("md1",
                      f"/api/v1/reverse-acceptance-requests/{req['id']}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 0)
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="clean_store").bags, 10)

    def test_correction_never_negative_used_onward(self):
        hid = self._accepted_handover(10)
        # Production mills 8 of the 10 bags: only 2 left in holding.
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 8,
                       "powder_kg": "664"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("raw1", "/api/v1/record-corrections/",
                      {"resource": "production-handovers",
                       "record_id": hid,
                       "requested_change": "Bags were 5",
                       "reason": "Miscount",
                       "proposed_fields": {"bags": 5},
                       "discussed_with_receiver": True})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        used = r.json()["data"]["used_onward"]
        self.assertEqual(used["used_onward"], 8)
        self.assertTrue(used["would_go_negative"])
        self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                  {"decision": "approve"})
        r = self.patch("raw1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"bags": 5}})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 2)

    def test_money_amount_correction_and_reverse(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=3)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 2,
                   "customer_name": "Adaeze"})
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "16200"})
        mid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                  {"amount": "16200", "entry_type": "full"})
        # Correct amount down is refused below accepted; reverse
        # acceptance returns the money to the sender instead.
        r = self.post("sm1", "/api/v1/record-corrections/",
                      {"resource": "money-handovers", "record_id": mid,
                       "requested_change": "Amount was 15000",
                       "reason": "Wrong amount",
                       "proposed_fields": {"amount": "15000"},
                       "discussed_with_receiver": True})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                  {"decision": "approve"})
        r = self.patch("sm1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"amount": "15000"}})
        self.assertEqual(r.status_code, 422, r.content)
        # Receiver reverse-acceptance on a fresh correction.
        RecordCorrection.objects.filter(pk=cid).update(status="rejected")
        r = self.post("sm1", "/api/v1/record-corrections/",
                      {"resource": "money-handovers", "record_id": mid,
                       "requested_change": "Reverse it",
                       "reason": "Wrong amount",
                       "proposed_fields": {"amount": "15000"},
                       "discussed_with_receiver": True})
        cid2 = r.json()["data"]["id"]
        r = self.post("gm1",
                      f"/api/v1/record-corrections/{cid2}/receiver-stance/",
                      {"stance": "reverse", "reason": "Returning money"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotEqual(MoneyHandover.objects.get(pk=mid).status,
                            "returned")
        r = self.get("md1", "/api/v1/reverse-acceptance-requests/")
        req = r.json()["data"][0]
        r = self.post("md1",
                      f"/api/v1/reverse-acceptance-requests/{req['id']}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        # Sarah 2026-12-30: reversed money waits for the sender
        # (Confirm return / Against the return), frozen Pending.
        _mh = MoneyHandover.objects.get(pk=mid)
        self.assertEqual(_mh.status, "review")
        self.assertEqual(_mh.dispute_stage, "rejected_waiting_sender")
        # Frozen Pending: not Available to send until the sender
        # confirms the return.
        totals = self.custody("sm1")["totals"]
        self.assertEqual(Decimal(str(totals["cash_to_send"])),
                         Decimal("0"))
        r = self.post("sm1",
                      f"/api/v1/money-handovers/{mid}/confirm-return/",
                      {"amount": "16200"})
        self.assertEqual(r.status_code, 200, r.content)
        totals = self.custody("sm1")["totals"]
        self.assertEqual(Decimal(str(totals["cash_to_send"])),
                         Decimal("16200"))

    def test_no_acceptance_adjustment_moves_stock(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=10)
        r = self.post("fin1", "/api/v1/stock-adjustments/",
                      {"material": "maize", "adjustment_packs": -3,
                       "reason": "Damaged packs"})
        self.assertEqual(r.status_code, 201, r.content)
        aid = r.json()["data"]["id"]
        r = self.post("md1", f"/api/v1/stock-adjustments/{aid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 7)
        # Milling (no-acceptance) correction moves flour.
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=10)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 5,
                       "powder_kg": "415"})
        mid = r.json()["data"]["id"]
        r = self.post("prod1", "/api/v1/record-corrections/",
                      {"resource": "milling-records", "record_id": mid,
                       "requested_change": "Powder was 400",
                       "reason": "Scale re-read",
                       "proposed_fields": {"powder_kg": "400"}})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                  {"decision": "approve"})
        r = self.patch("prod1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"powder_kg": "400"}})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(PowderHolding.objects.get(
            officer=self.prod, material="maize").kg, Decimal("400"))


class WeekdayReportTests(Base):
    """Item 33."""

    def test_sales_by_weekday_mon_sun_split_and_sum(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=20)
        SalesManagerStock.objects.create(officer=self.gm, material="wheat",
                                         pack_size_kg=10, packs=20)
        monday = TODAY - timedelta(days=TODAY.weekday())
        # Maize SM sale Monday + next Monday (aggregation), wheat
        # direct sale Wednesday.
        for day, packs in ((monday, 1), (monday + timedelta(days=7), 2)):
            ReportedSale.objects.create(
                date=day, material="maize", pack_size_kg=10, packs=packs,
                unit_price=Decimal("9000"),
                total=Decimal("9000") * packs, buyer="Adaeze",
                recorded_by=self.sm)
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "wheat", "qty_sold": 1,
                       "buyer_name": "Buyer", "amount_paid": "8000",
                       "payment_method": "cash", "payment_status": "full",
                       "date": (monday + timedelta(days=2)).isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        start = monday.isoformat()
        end = (monday + timedelta(days=13)).isoformat()
        r = self.get("md1", f"/api/v1/reports/?period=custom&start={start}&end={end}")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        charts = (data.get("figures") or data).get("charts") or \
            data.get("charts") or {}
        weekday = charts.get("sales_by_weekday") or \
            data.get("sales_by_weekday")
        self.assertIsNotNone(weekday, data.keys())
        self.assertEqual([x["weekday"] for x in weekday],
                         ["Monday", "Tuesday", "Wednesday", "Thursday",
                          "Friday", "Saturday", "Sunday"])
        self.assertEqual(Decimal(weekday[0]["maize_amount"]),
                         Decimal("27000"))
        self.assertEqual(Decimal(weekday[2]["wheat_amount"]),
                         Decimal("8000"))
        self.assertEqual(Decimal(weekday[1]["total_amount"]),
                         Decimal("0"))
        total = sum(Decimal(x["total_amount"]) for x in weekday)
        self.assertEqual(total, Decimal("35000"))


class EndToEndTests(Base):
    """E2E role workflow procurement -> MD, figures matching."""

    def test_procurement_to_md(self):
        # Procurement: raw receipt 30 maize bags.
        r = self.post("raw1", "/api/v1/raw-receipts/",
                      {"material_type": "maize", "supplier": "Supplier A",
                       "num_bags": 30})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.balance("raw1", "raw_store_bags",
                                      "maize")["total"], 30)
        # Cleaning: issue 20, return 20 final.
        r = self.post("raw1", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": "Abdullahi",
                       "issued_bags": 20})
        self.assertEqual(r.status_code, 201, r.content)
        jid = r.json()["data"]["id"]
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 20, "return_type": "final"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.balance("raw1", "clean_store_bags",
                                      "maize")["total"], 20)
        # Production handover 10 bags, accept.
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                  {"received_bags": 10, "entry_type": "full"})
        # Milling 10 bags -> 830kg flour; packaging 80 packs (800kg).
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 10,
                       "powder_kg": "830"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 80,
                       "pack_size_kg": "10"})
        self.assertEqual(r.status_code, 201, r.content)
        flour = self.balance("prod1", "milled_flour", "maize")
        self.assertEqual(Decimal(str(flour["total"])), Decimal("30"))
        self.assertEqual(self.balance("prod1", "packs_in_hand",
                                      "maize")["total"], 80)
        # Bran receipt 15 sacks.
        r = self.post("raw1", "/api/v1/bran/receipts/",
                      {"material_type": "maize", "qty_sacks": 15})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertEqual(self.balance("raw1", "bran_bags",
                                      "maize")["total"], 15)
        # Finished handover 80 -> finished store accept.
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 80, "recipient": self.fin.pk})
        fid = r.json()["data"]["id"]
        self.post("fin1", f"/api/v1/finished-handovers/{fid}/accept/",
                  {"received_packs": 80, "entry_type": "full"})
        # Sales handover 30 -> SM; 10 -> GM for direct sales.
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 30, "recipient": self.sm.pk})
        sid = r.json()["data"]["id"]
        self.post("sm1", f"/api/v1/sales-handovers/{sid}/accept/",
                  {"received_packs": 30, "entry_type": "full"})
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 10, "recipient": self.gm.pk})
        gid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/sales-handovers/{gid}/accept/",
                  {"received_packs": 10, "entry_type": "full"})
        # SM sells 10 packs: gross 90000, expected 81000.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 10,
                       "customer_name": "Adaeze Okafor",
                       "customer_phone": "0803"})
        self.assertEqual(r.status_code, 201, r.content)
        # GM direct sells 4: 4 x 7500 = 30000.
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 4,
                       "buyer_name": "Direct Buyer",
                       "amount_paid": "30000", "payment_method": "cash",
                       "payment_status": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        # SM money -> GM accept; GM -> MD by source, MD accepts.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "81000"})
        mid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                  {"amount": "81000", "entry_type": "full"})
        for amount, source in (("81000", "sales_manager_money"),
                               ("30000", "direct_sales")):
            r = self.post("gm1", "/api/v1/money-handovers/",
                          {"method": "transfer", "amount": amount,
                           "source": source})
            self.assertEqual(r.status_code, 201, r.content)
            hid2 = r.json()["data"]["id"]
            r = self.post("md1",
                          f"/api/v1/money-handovers/{hid2}/receipts/",
                          {"amount": amount, "entry_type": "full"})
            self.assertEqual(r.status_code, 201, r.content)
        # Final sweep: every figure matches, nothing negative.
        md_totals = self.custody("md1")["totals"]
        self.assertEqual(Decimal(str(md_totals["cash_received_by_md"])),
                         Decimal("111000"))
        sm_totals = self.custody("sm1")["totals"]
        self.assertEqual(Decimal(str(sm_totals["gross_sold_money"])),
                         Decimal("90000"))
        self.assertEqual(Decimal(str(sm_totals["cash_to_send"])),
                         Decimal("0"))
        self.assertEqual(self.balance("sm1", "packs_in_hand",
                                      "maize")["total"], 20)
        gm_totals = self.custody("gm1")["totals"]
        sources = {s["key"]: s for s in gm_totals["send_to_md_sources"]}
        self.assertEqual(Decimal(str(sources["direct_sales"]["available"])),
                         Decimal("0"))
        self.assertEqual(
            Decimal(str(sources["sales_manager_money"]["available"])),
            Decimal("0"))
        # Report weekday sum = total sales (90000 + 30000).
        r = self.get("md1", "/api/v1/reports/?period=custom"
                     f"&start={TODAY.isoformat()}&end={TODAY.isoformat()}")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        charts = (data.get("figures") or data).get("charts") or {}
        weekday = charts["sales_by_weekday"]
        self.assertEqual(sum(Decimal(x["total_amount"])
                             for x in weekday), Decimal("120000"))
        # No negative balance anywhere in custody sweep.
        for who in ("md1", "gm1", "raw1", "prod1", "fin1", "sm1"):
            for row in self.custody(who)["balances"]:
                if row["available"] is not None:
                    self.assertGreaterEqual(
                        Decimal(str(row["available"])), 0, (who, row))
