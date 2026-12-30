"""Handover workflow (owner 2026-12-26).

Send = pending queue only; goods/money remain in sender custody until
the receiver accepts; reject/return needs a reason and stays with the
sender; receiver sees/opens pending handovers; every handover is in
the MD daily report; note optional; correction edit returns to the
requester; FG direct-sales issue to GM/MD only; warehouse delivery
fields; direct-sale price is the MD-set company price, locked.
"""
import json
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from api_v1.models import BranCollection, Notification, RecordCorrection
from bag_stock.models import (BagPosition, FinishedHandover,
                              FinishedProductionStock, FinishedStoreStock,
                              MillingRecord, ProductionHolding,
                              ProductionTransfer, SalesGoodsHandover,
                              SalesManagerStock)
from commerce.models import MoneyHandover, ReportedSale
from finished_store.models import Warehouse, WarehouseDelivery
from pricing.models import PriceConfig
from sales.models import DirectSalePayment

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


class HandoverWorkflowTests(TestCase):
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
                channel=channel, material_type=mat,
                product_size="10kg", price_per_unit=Decimal(price),
                effective_from="2026-01-01", created_by=self.md)

    def seed_stage2(self):
        """Opening stock for Stage 2 balance block (test fixture)."""
        from decimal import Decimal as _D
        from bag_stock.models import (BagPosition as _BP,
            FinishedProductionStock as _FPS, FinishedStoreStock as _FSS,
            PowderHolding as _PH, ProductionHolding as _PRH,
            SalesManagerStock as _SMS)
        from api_v1.models import OpeningBalance as _OB
        for _m in ("maize", "wheat"):
            for _loc in ("raw_store", "clean_store", "cleaning"):
                _BP.objects.update_or_create(material=_m, location=_loc,
                                             defaults={"bags": 10000})
            _FSS.objects.update_or_create(material=_m, pack_size_kg=10,
                                          defaults={"packs": 10000})
            _OB.objects.create(
                staff_id=getattr(self, "raw", self.md).pk,
                balance_type="bran_bags", material=_m, quantity=10000,
                delta=10000, entered_by_id=self.md.pk)
            for _u in (getattr(self, "sm", None), getattr(self, "gm", None)):
                if _u is not None:
                    _SMS.objects.update_or_create(
                        officer=_u, material=_m, pack_size_kg=10,
                        defaults={"packs": 10000})
            if getattr(self, "prod", None) is not None:
                _PRH.objects.update_or_create(officer=self.prod,
                    material=_m, defaults={"bags": 10000})
                _PH.objects.update_or_create(officer=self.prod,
                    material=_m, defaults={"kg": _D("1000000")})
                _FPS.objects.update_or_create(officer=self.prod,
                    material=_m, pack_size_kg=10,
                    defaults={"packs": 10000})
        for _u in (getattr(self, "sm", None), getattr(self, "gm", None)):
            if _u is not None:
                _OB.objects.create(staff_id=_u.pk, balance_type="money",
                    material="", quantity=10000000, delta=10000000,
                    entered_by_id=self.md.pk)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def post(self, who, path, body=None):
        return self.client.post(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def patch(self, who, path, body=None):
        return self.client.patch(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    # ------------------------------------------------ production ----
    def test_production_pending_stays_sender_accept_moves(self):
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=50)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        # Pending: sender balance unchanged, receiver holding empty.
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="clean_store").bags, 50)
        self.assertFalse(ProductionHolding.objects.filter(
            officer=self.prod).exists())
        # Receiver sees it in list, incoming queue and detail/receipt.
        lst = self.get("prod1", "/api/v1/production-handovers/?box=incoming")
        self.assertIn(hid, [x["id"] for x in lst.json()["data"]])
        inc = self.get("prod1", "/api/v1/handovers/incoming/")
        self.assertIn(hid, [x["id"] for x in
                            inc.json()["data"]["figures"]["incoming"]])
        det = self.get("prod1", f"/api/v1/production-handovers/{hid}/")
        self.assertEqual(det.status_code, 200, det.content)
        self.assertEqual(det.json()["data"]["status"], "pending")
        # Sender cannot accept own handover.
        r = self.post("raw1", f"/api/v1/production-handovers/{hid}/accept/",
                      {"password": PW})
        self.assertIn(r.status_code, (403, 422), r.content)
        # Receiver accepts (signed): move happens now, exactly once.
        r = self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                      {"password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "accepted")
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="clean_store").bags, 40)
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 10)
        r = self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["data"].get("idempotent"))
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 10)

    def test_production_reject_reason_stays_sender_notified(self):
        BagPosition.objects.create(material="wheat", location="clean_store",
                                   bags=20)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "wheat", "bags": 5})
        hid = r.json()["data"]["id"]
        r = self.post("prod1", f"/api/v1/production-handovers/{hid}/reject/",
                      {})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "reason_required")
        r = self.post("prod1", f"/api/v1/production-handovers/{hid}/reject/",
                      {"reason": "Bags are wet"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "disputed")
        self.assertEqual(r.json()["data"]["dispute_stage"],
                         "rejected_waiting_sender")
        self.assertEqual(BagPosition.objects.get(
            material="wheat", location="clean_store").bags, 20)
        self.assertFalse(ProductionHolding.objects.filter(
            officer=self.prod, material="wheat").exists())
        self.assertTrue(Notification.objects.filter(
            user_id=self.raw.pk).exists())

    # -------------------------------------------------- finished ----
    def test_finished_accept_and_partial_move_on_accept_only(self):
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=30)
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 12})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        # Pending: production keeps packs, store has none.
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod).packs, 30)
        self.assertFalse(FinishedStoreStock.objects.filter(
            material="maize").exists())
        # Receiver sees + opens it.
        lst = self.get("fin1", "/api/v1/finished-handovers/?incoming=1")
        self.assertIn(hid, [x["id"] for x in lst.json()["data"]])
        self.assertEqual(self.get(
            "fin1", f"/api/v1/finished-handovers/{hid}/").status_code, 200)
        # Partial receipt moves only those packs.
        r = self.post("fin1", f"/api/v1/finished-handovers/{hid}/receipts/",
                      {"packs": 5, "is_final": False})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod).packs, 25)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 5)
        # Over-receipt refused; sender cannot record receipts.
        r = self.post("fin1", f"/api/v1/finished-handovers/{hid}/receipts/",
                      {"packs": 99, "is_final": True})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("prod1", f"/api/v1/finished-handovers/{hid}/receipts/",
                      {"packs": 1, "is_final": False})
        self.assertIn(r.status_code, (403, 422), r.content)
        # Accept the rest.
        r = self.post("fin1", f"/api/v1/finished-handovers/{hid}/accept/",
                      {"password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "accepted")
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod).packs, 18)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 12)
        # Re-accept is idempotent and cannot double-move.
        r = self.post("fin1", f"/api/v1/finished-handovers/{hid}/accept/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["data"].get("idempotent"))
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 12)

    def test_finished_reject_stays_with_production(self):
        FinishedProductionStock.objects.create(
            officer=self.prod, material="wheat", pack_size_kg=10, packs=8)
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 8})
        hid = r.json()["data"]["id"]
        r = self.post("fin1", f"/api/v1/finished-handovers/{hid}/return/",
                      {"reason": "Packs torn"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "disputed")
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod).packs, 8)
        self.assertFalse(FinishedStoreStock.objects.filter(
            material="wheat").exists())

    # ----------------------------------------------------- sales ----
    def test_sales_pending_stays_store_accept_moves_reject_stays(self):
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 6,
                       "recipient": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 20)
        self.assertFalse(SalesManagerStock.objects.filter(
            officer=self.sm).exists())
        lst = self.get("sm1", "/api/v1/sales-handovers/?box=incoming")
        self.assertIn(hid, [x["id"] for x in lst.json()["data"]])
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                      {"password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 14)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm).packs, 6)
        # Second handover rejected with reason: stays in store.
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 4,
                       "recipient": self.sm.pk})
        hid2 = r.json()["data"]["id"]
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid2}/reject/",
                      {"reason": "Wrong material"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "disputed")
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 14)

    def test_fg_direct_sales_issue_gm_md_only(self):
        FinishedStoreStock.objects.create(
            material="wheat", pack_size_kg=10, packs=10)
        # SM is not a direct-sales-issue recipient.
        r = self.post("fin1", "/api/v1/direct-sales-issues/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 2,
                       "recipient": self.sm.pk})
        self.assertEqual(r.status_code, 422, r.content)
        # GM accepts goods issued for direct sales.
        r = self.post("fin1", "/api/v1/direct-sales-issues/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 3,
                       "recipient": self.gm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        self.assertEqual(FinishedStoreStock.objects.get(
            material="wheat").packs, 10)
        lst = self.get("gm1", "/api/v1/direct-sales-issues/?box=incoming")
        self.assertIn(hid, [x["id"] for x in lst.json()["data"]])
        r = self.post("gm1", f"/api/v1/direct-sales-issues/{hid}/accept/",
                      {"password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.gm, material="wheat").packs, 3)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="wheat").packs, 7)
        # MD can also receive; MD rejects with reason, goods stay.
        r = self.post("fin1", "/api/v1/direct-sales-issues/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 2,
                       "recipient": self.md.pk})
        hid2 = r.json()["data"]["id"]
        r = self.post("md1", f"/api/v1/direct-sales-issues/{hid2}/reject/",
                      {"reason": "Not today"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="wheat").packs, 7)

    # ----------------------------------------------------- money ----
    def test_money_pending_stays_sender_confirm_moves_reject_stays(self):
        ReportedSale.objects.create(
            date="2026-12-10", material="maize", pack_size_kg=10, packs=1,
            unit_price="10000", total="10000", recorded_by=self.sm)
        # No commission config: expected == total.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "transfer", "amount": "10000"})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        cust = self.get("sm1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b["quantity"] for b in cust["balances"]}
        self.assertEqual(by_key["money_in_hand"], 10000)  # still sender's
        # Receiver lists/opens it.
        lst = self.get("gm1", "/api/v1/money-handovers/?box=incoming")
        self.assertIn(hid, [x["id"] for x in lst.json()["data"]])
        self.assertEqual(self.get(
            "gm1", f"/api/v1/money-handovers/{hid}/").status_code, 200)
        # MD (not the receiver) cannot confirm or receipt it.
        r = self.post("md1", f"/api/v1/money-handovers/{hid}/confirm/", {})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", f"/api/v1/money-handovers/{hid}/receipts/",
                      {"amount": "10000"})
        self.assertEqual(r.status_code, 403, r.content)
        # Receiver receipts = accept; money leaves sender.
        r = self.post("gm1", f"/api/v1/money-handovers/{hid}/receipts/",
                      {"amount": "10000"})
        self.assertEqual(r.status_code, 201, r.content)
        cust = self.get("sm1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b["quantity"] for b in cust["balances"]}
        self.assertEqual(by_key["money_in_hand"], 0)
        # Reject path: reason required, money stays with sender.
        # Sarah 2026-12-29: GM must choose the money source.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "transfer", "amount": "4000",
                       "source": "sales_manager_money"})
        hid2 = r.json()["data"]["id"]
        r = self.post("md1", f"/api/v1/money-handovers/{hid2}/reject/", {})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("md1", f"/api/v1/money-handovers/{hid2}/reject/",
                      {"reason": "Amount wrong"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "review")
        self.assertEqual(MoneyHandover.objects.get(pk=hid2).reason,
                         "Amount wrong")

    # ---------------------------------------------- daily report ----
    def test_md_daily_report_includes_all_handovers(self):
        from api_v1.models import OpeningBalance as _OB
        _OB.objects.create(staff_id=self.sm.pk, balance_type="money",
            material="", quantity=10000, delta=10000,
            entered_by_id=self.md.pk)
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=50)
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=9)
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=9)
        r1 = self.post("raw1", "/api/v1/production-handovers/",
                       {"material": "maize", "bags": 10})
        self.post("prod1",
                  f"/api/v1/production-handovers/{r1.json()['data']['id']}/accept/",
                  {"password": PW})
        r2 = self.post("prod1", "/api/v1/finished-handovers/",
                       {"material": "maize", "pack_size_kg": "10", "packs": 4})
        self.post("fin1",
                  f"/api/v1/finished-handovers/{r2.json()['data']['id']}/reject/",
                  {"reason": "Short count"})
        r3 = self.post("fin1", "/api/v1/sales-handovers/",
                       {"material": "maize", "pack_size_kg": "10", "packs": 2,
                        "recipient": self.sm.pk})
        r4 = self.post("sm1", "/api/v1/money-handovers/",
                       {"method": "transfer", "amount": "5000"})
        rep = self.get("md1", "/api/v1/reports/daily-records/")
        self.assertEqual(rep.status_code, 200, rep.content)
        figures = rep.json()["data"]["figures"]
        rows = {(x["type"], x["id"]): x for x in figures["handovers"]}
        for res, resp in (("production-handovers", r1),
                          ("finished-handovers", r2),
                          ("sales-handovers", r3),
                          ("money-handovers", r4)):
            row = rows[(res, resp.json()["data"]["id"])]
            self.assertTrue(row["sender"]["full_name"])
            self.assertTrue(row["receiver"]["full_name"])
            self.assertIn("quantity", row)
            self.assertIn("status", row)
        self.assertEqual(rows[("production-handovers",
                               r1.json()["data"]["id"])]["status"], "accepted")
        self.assertEqual(rows[("finished-handovers",
                               r2.json()["data"]["id"])]["status"], "disputed")
        self.assertEqual(rows[("finished-handovers",
                               r2.json()["data"]["id"])]["reason"],
                         "Short count")


    # --------------------------- report summary periods ----
    def test_handovers_in_report_summary_all_periods_md_gm(self):
        from datetime import timedelta
        from django.utils import timezone
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=50)
        r1 = self.post("raw1", "/api/v1/production-handovers/",
                       {"material": "maize", "bags": 6})
        hid = r1.json()["data"]["id"]
        # Backdate one handover 40 days: only in "all".
        old = ProductionTransfer.objects.create(
            material="wheat", bags=3, sent_by=self.raw,
            recipient=self.prod, status="accepted",
            date=timezone.localdate() - timedelta(days=40))
        ProductionTransfer.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=40))
        for user in ("md1", "gm1"):
            for period, expect in (("daily", "today"), ("weekly", "week"),
                                   ("monthly", "month"), ("all", "all")):
                rep = self.get(user, f"/api/v1/reports/?period={period}")
                self.assertEqual(rep.status_code, 200, rep.content)
                fig = rep.json()["data"]["figures"]
                ids = {(x["type"], x["id"]) for x in fig["handovers"]}
                self.assertIn(("production-handovers", hid), ids,
                              (user, period))
                self.assertEqual(fig["period"], expect)
                self.assertEqual(fig["handover_count"],
                                 len(fig["handovers"]))
                self.assertIn("handovers_by_status", fig)
            # old row only in all
            rep = self.get(user, "/api/v1/reports/?period=daily")
            ids = {x["id"] for x in rep.json()["data"]["figures"]["handovers"]
                   if x["type"] == "production-handovers"}
            self.assertNotIn(old.pk, ids)
            rep = self.get(user, "/api/v1/reports/?period=all")
            ids = {x["id"] for x in rep.json()["data"]["figures"]["handovers"]
                   if x["type"] == "production-handovers"}
            self.assertIn(old.pk, ids)
        # Dedicated period endpoints carry the same section.
        for path in ("/api/v1/reports/weekly/",
                     "/api/v1/reports/monthly-snapshot/",
                     "/api/v1/reports/daily-records/"):
            rep = self.get("gm1", path)
            self.assertEqual(rep.status_code, 200, rep.content)
            ids = {(x["type"], x["id"])
                   for x in rep.json()["data"]["figures"]["handovers"]}
            self.assertIn(("production-handovers", hid), ids, path)
        # Stage 3: full factory report is MD+GM only.
        for user in ("sm1", "prod1"):
            rep = self.get(user, "/api/v1/reports/?period=all")
            self.assertEqual(rep.status_code, 403, (user, rep.content))

    # ------------------------------------------------------ bran ----
    def test_bran_reject_reason_balance_stays(self):
        self.seed_stage2()
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Buyer",
                       "customer_phone": "0800", "bags": 3})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/reject/", {})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/reject/",
                      {"reason": "Customer did not pay"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "rejected")
        self.assertIsNone(BranCollection.objects.get(pk=cid).bran_sale_id)

    # ------------------------------------- note optional/packaging ----
    def test_packaging_client_flour_ignored_locked_calculation(self):
        self.seed_stage2()
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 8,
                       "pack_size_kg": "10", "powder_used_kg": "84"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["flag_level"], "normal")  # packaging tier removed
        self.assertFalse(r.json()["data"]["flagged_for_md"])
        self.assertEqual(str(r.json()["data"]["powder_used_kg"]), "80")

    # ------------------------------------------------ correction ----
    def test_correction_edit_returns_to_requester_only(self):
        rec = MillingRecord.objects.create(
            date="2026-12-10", material="maize", shift="morning", bags=10,
            powder_kg="830", officer=self.prod)
        r = self.post("prod1", "/api/v1/record-corrections/",
                      {"resource": "milling-records", "record_id": rec.pk,
                       "requested_change": "Bags were 9 not 10",
                       "reason": "Miscount",
                       "proposed_fields": {"bags": 9}})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["edit_by"], self.prod.pk)
        self.assertTrue(r.json()["data"]["can_edit"])
        self.assertIn("bags", r.json()["data"]["editable_fields"])
        # MD cannot enter the corrected data himself.
        r = self.patch("md1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"bags": 9}})
        self.assertEqual(r.status_code, 403, r.content)
        # Requester edits and resubmits; one-time only.
        r = self.patch("prod1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"bags": 9}})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["old_values"], {"bags": "10"})
        self.assertEqual(r.json()["data"]["new_values"], {"bags": "9"})
        self.assertTrue(r.json()["data"]["edited"])
        r = self.patch("prod1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"bags": 8}})
        self.assertEqual(r.status_code, 409, r.content)
        # Same record/receipt shows edited with old + new.
        det = self.get("prod1", f"/api/v1/milling-records/{rec.pk}/")
        self.assertEqual(det.status_code, 200, det.content)
        data = det.json()["data"]
        self.assertEqual(data["bags"], 9)
        self.assertTrue(data["edited"])
        self.assertEqual(data["corrections"][0]["old_values"], {"bags": "10"})
        self.assertEqual(data["corrections"][0]["new_values"], {"bags": "9"})

    # ------------------------------------------- warehouse delivery ----
    def test_warehouse_delivery_fields_and_stock_on_verify(self):
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=15)
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Kaduna Warehouse", "state": "Kaduna"})
        _wid = r.json()["data"]["id"]
        self.client.put("/api/v1/warehouse-prices/",
                        data='{"maize_price": "8000", "wheat_price": "8500"}',
                        content_type="application/json",
                        HTTP_AUTHORIZATION=f"Bearer {self.tokens['md1']}")
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"warehouse_id": _wid,
                       "driver_name": "Driver A", "driver_phone": "0801",
                       "quantity": 5, "material": "maize",
                       "warehouse_name": "Kaduna Warehouse", "state": "Kaduna",
                       "receiver_name": "Receiver B",
                       "receiver_phone": "0802"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["driver_name"], "Driver A")
        self.assertEqual(d["driver_phone"], "0801")
        self.assertEqual(d["state"], "Kaduna")
        self.assertEqual(d["supply_to"], "Receiver B")
        self.assertEqual(d["supply_to_phone"], "0802")
        self.assertEqual(d["warehouse_name"], "Kaduna Warehouse")
        self.assertEqual(d["warehouse_id"], _wid)
        # Pending: goods remain in finished-store stock.
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 15)
        r = self.post("gm1", f"/api/v1/warehouse-deliveries/{d['id']}/verify/",
                      {"password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 10)
        self.assertEqual(WarehouseDelivery.objects.get(
            pk=d["id"]).status, "accepted")

    # ------------------------------------------------ direct sale ----
    def test_direct_sale_price_locked_paid_method_full_part(self):
        self.seed_stage2()
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit="7500", effective_from="2026-12-01",
            created_by=self.md)
        # GM tries to set his own price: server locks MD price.
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "product_size": "10kg",
                       "qty_sold": 2, "unit_price": "9999",
                       "buyer_name": "Walk-in", "amount_paid": "10000",
                       "payment_method": "transfer",
                       "payment_status": "partial"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["unit_price"], "7500.00")
        self.assertEqual(d["total_sale_value"], "15000.00")
        self.assertEqual(d["amount_paid"], "10000.00")
        self.assertEqual(d["payment_method"], "transfer")
        self.assertEqual(d["payment_status"], "partial")
        self.assertEqual(d["payment_status_label"], "Partial")
        self.assertEqual(d["status"], "completed")
        self.assertEqual(d["status_label"], "Completed")
        self.assertEqual(d["outstanding_balance"], "5000.00")
        self.assertEqual(d["balance"], "5000.00")
        sale = DirectSalePayment.objects.get(pk=d["id"])
        self.assertEqual(sale.amount_received_transfer, Decimal("10000"))
        self.assertEqual(sale.payment_type, "partial")
        # Full cash payment.
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 1,
                       "buyer_name": "Cash Buyer", "amount_paid": "7500",
                       "payment_method": "cash",
                       "payment_status": "full"})
        d = r.json()["data"]
        self.assertEqual(d["payment_status"], "full")
        self.assertEqual(d["balance"], "0.00")
        # Price endpoint for the form; no MD price -> clear 422.
        r = self.get("gm1", "/api/v1/direct-sales/price/?material=maize")
        self.assertEqual(r.json()["data"]["unit_price"], "7500.00")
        PriceConfig.objects.filter(channel="company",
                                   material_type="wheat").delete()
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "wheat", "qty_sold": 1,
                       "amount_paid": "0", "payment_method": "cash",
                       "payment_status": "partial",
                       "buyer_name": "No Price"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "direct_price_not_set")

    # ------------------------------------------- confirm return ----
    def test_confirm_return_sender_only_partial_closes(self):
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=50)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10})
        hid = r.json()["data"]["id"]
        # Viewer status: sender Pending, receiver Waiting.
        self.assertEqual(r.json()["data"]["viewer_status"], "pending")
        det = self.get("prod1", f"/api/v1/production-handovers/{hid}/")
        self.assertEqual(det.json()["data"]["viewer_status"], "waiting")
        self.assertEqual(det.json()["data"]["direction"], "incoming")
        # Cannot confirm before rejection.
        r = self.post("raw1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"quantity": 10})
        self.assertEqual(r.status_code, 409, r.content)
        # Receiver rejects with reason.
        r = self.post("prod1", f"/api/v1/production-handovers/{hid}/reject/",
                      {"reason": "Wet bags"})
        self.assertEqual(r.status_code, 200, r.content)
        # Receiver cannot confirm the return; only sender.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"quantity": 10})
        self.assertEqual(r.status_code, 403, r.content)
        # More than sent refused.
        r = self.post("raw1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"quantity": 11})
        self.assertEqual(r.status_code, 422, r.content)
        # Sarah 2026-12-29: short return without shortage
        # confirmation stays open with the exact message.
        r = self.post("raw1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"quantity": 8})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is partial, not full.",
                      r.json()["message"])
        # With shortage confirmed it closes with shortage; the
        # missing 2 bags leave sender stock, never phantom.
        r = self.post("raw1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"quantity": 8, "shortage_confirmed": True,
                       "shortage_reason": "2 bags torn"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        self.assertEqual(d["status"], "shortage_waiting_md")
        self.assertEqual(d["status_label"], "Shortage: waiting for MD")
        self.assertEqual(d["return_confirmed_qty"], "8")
        self.assertEqual(d["return_short_qty"], "2")
        self.assertEqual(BagPosition.objects.get(
            material="maize", location="clean_store").bags, 48)
        # Receiver notified of confirmation; second confirm refused.
        self.assertTrue(Notification.objects.filter(
            user_id=self.prod.pk, event_key__startswith="return_confirmed").exists())
        r = self.post("raw1",
                      f"/api/v1/production-handovers/{hid}/confirm-return/",
                      {"quantity": 8, "shortage_confirmed": True})
        self.assertEqual(r.status_code, 409, r.content)

    def test_confirm_return_finished_full_qty_default(self):
        h = FinishedHandover.objects.create(
            date="2026-12-26", material="maize", pack_size_kg=10, packs=16,
            sent_by=self.prod, recipient=self.fin, status="returned",
            reason="Wrong count")
        r = self.post("prod1",
                      f"/api/v1/finished-handovers/{h.id}/confirm-return/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "returned_confirmed")
        self.assertEqual(r.json()["data"]["return_confirmed_qty"], "16")
