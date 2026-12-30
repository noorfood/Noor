"""v2 gap endpoint tests (G1-G14)."""
import json
from datetime import date

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from accounts.models import User
from .models import ApiRecord, Attachment, Device

PW = "DemoPass123!"


def make_user(username, role, store_type=None):
    mapping = {"md": ("md", None), "gm": ("manager", None),
               "raw_store": ("store_officer", "raw"),
               "finished_store": ("store_officer", "finished"),
               "production": ("production_officer", None),
               "sales_manager": ("sales_manager", None)}
    r, st = mapping[role]
    u = User(username=username, full_name=username.title(), role=r,
             store_type=store_type or st, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    _h = PBKDF2PasswordHasher(); _h.iterations = 1000
    u.password_hash = make_password(PW, hasher=_h); u.save()
    return u


class GapTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store"); self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store"); self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def seed_stage2(self):
        """Opening stock for Stage 2 balance block (test fixture)."""
        from decimal import Decimal as _D
        from bag_stock.models import (BagPosition as _BP,
            FinishedProductionStock as _FPS, FinishedStoreStock as _FSS,
            PowderHolding as _PH, ProductionHolding as _PRH,
            SalesManagerStock as _SMS)
        from api_v1.models import OpeningBalance as _OB
        from pricing.models import PriceConfig as _PC
        for _m in ("maize", "wheat"):
            _PC.objects.get_or_create(
                channel="sales_manager", material_type=_m,
                product_size="10kg", effective_from="2020-01-01",
                defaults={"price_per_unit": "5000",
                          "created_by": self.md})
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
            {"username": username, "password": PW, "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def hdr(self, who):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json", **self.hdr(who))

    def get(self, who, path):
        return self.client.get(path, **self.hdr(who))

    # G1/G2
    def test_directory_and_prices_for_sm(self):
        r = self.get("raw1", "/api/v1/staff/directory/")
        self.assertEqual(r.status_code, 200, r.content)
        row = r.json()["data"][0]
        self.assertEqual(set(row), {"id", "name", "full_name", "role", "store_type", "store", "phone", "md_phone"})
        r = self.get("sm1", "/api/v1/staff/directory/?role=production")
        self.assertEqual([x["id"] for x in r.json()["data"]], [self.prod.pk])
        self.post("md1", "/api/v1/prices/", {"channel": "sales_manager",
                    "product_size": "10kg", "price_per_unit": "5000"})
        self.assertEqual(self.get("sm1", "/api/v1/prices/").status_code, 200)
        self.assertEqual(self.get("gm1", "/api/v1/prices/").status_code, 200)
        self.assertEqual(self.post("sm1", "/api/v1/prices/", {}).status_code, 403)

    # G4 incoming lists/detail + G3 aggregates
    def test_incoming_handovers_and_aggregates(self):
        self.seed_stage2()
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10, "recipient": self.prod.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        lst = self.get("prod1", "/api/v1/production-handovers/")
        self.assertIn(hid, [x["id"] for x in lst.json()["data"]])
        self.assertEqual(self.get("prod1", f"/api/v1/production-handovers/{hid}/").status_code, 200)
        self.assertEqual(self.get("fin1", f"/api/v1/production-handovers/{hid}/").status_code, 403)
        # finished + sales incoming
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 20,
                       "recipient": self.fin.pk})
        fid = r.json()["data"]["id"]
        self.assertIn(fid, [x["id"] for x in self.get("fin1", "/api/v1/finished-handovers/").json()["data"]])
        self.assertEqual(self.get("fin1", f"/api/v1/finished-handovers/{fid}/").status_code, 200)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 5,
                       "recipient": self.sm.pk})
        sid = r.json()["data"]["id"]
        self.assertIn(sid, [x["id"] for x in self.get("sm1", "/api/v1/sales-handovers/").json()["data"]])
        # aggregates carry figures + backward-compatible count/latest
        dash = self.get("md1", "/api/v1/dashboards/md/").json()["data"]
        self.assertIn("figures", dash); self.assertIn("count", dash); self.assertIn("latest", dash)
        stock = self.get("fin1", "/api/v1/stock/finished/").json()["data"]
        self.assertIn("finished_store", stock["balances"])
        aged = self.get("md1", "/api/v1/oversight/aged/").json()["data"]
        self.assertGreaterEqual(aged["figures"]["total_waiting"], 3)
        self.assertIn("aged_days", aged["figures"])
        self.assertIn("aged_total", aged["figures"])
        money = self.get("md1", "/api/v1/money/summary/").json()["data"]
        self.assertIn("money_handovers", money["figures"])
        # no profit/margin anywhere in figures
        self.assertNotIn("profit", json.dumps(dash).lower())
        self.assertNotIn("margin", json.dumps(dash).lower())

    # G5 cleaning close
    def test_cleaning_close_counts_differ(self):
        self.seed_stage2()
        r = self.post("raw1", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": "Cleaner A", "issued_bags": 10})
        jid = r.json()["data"]["id"]
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 9, "is_final": True,
                       "shortage_confirmed": True,
                       "shortage_reason": "1 bag missing"})
        self.assertEqual(r.status_code, 201, r.content)
        job = self.get("md1", f"/api/v1/cleaning-jobs/{jid}/").json()["data"]
        # Sarah 2026-12-29: final short + shortage confirmed closes
        # as Closed with shortage, flagged to the MD.
        self.assertEqual(job["status"], "shortage_waiting_md")
        self.assertTrue(job["counts_differ"])
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/close/", {"accept_difference": True})
        self.assertEqual(r.json()["data"]["status"],
                         "shortage_waiting_md")

    # G6 thread + review
    def test_thread_and_production_review(self):
        self.seed_stage2()
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 3,
                       "recipient": self.fin.pk})
        fid = r.json()["data"]["id"]
        self.post("fin1", f"/api/v1/finished-handovers/{fid}/flags/", {"note": "One pack torn"})
        self.post("fin1", f"/api/v1/finished-handovers/{fid}/messages/", {"note": "Please check"})
        thread = self.get("fin1", f"/api/v1/finished-handovers/{fid}/thread/").json()["data"]
        self.assertEqual(len(thread["messages"]), 2)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "shift": "morning", "bags": 5, "powder_kg": "450"})
        mid = r.json()["data"]["id"]
        self.assertEqual(self.post("prod1", f"/api/v1/milling-records/{mid}/review/",
                                   {"decision": "approve"}).status_code, 403)
        r = self.post("gm1", f"/api/v1/milling-records/{mid}/review/", {"decision": "approve"})
        self.assertEqual(r.json()["data"]["review_status"], "approved")
        st = self.get("md1", f"/api/v1/milling-records/{mid}/review-status/").json()["data"]
        self.assertEqual(st["review_status"], "approved")
        self.assertEqual(self.post("gm1", f"/api/v1/milling-records/{mid}/review/",
                                   {"decision": "reject"}).status_code, 409)

    # G7 stock adjustments list/detail
    def test_stock_adjustment_discovery(self):
        r = self.post("fin1", "/api/v1/stock-adjustments/",
                      {"material": "maize", "adjustment_packs": -2, "reason": "damaged"})
        aid = r.json()["data"]["id"]
        lst = self.get("md1", "/api/v1/stock-adjustments/")
        self.assertIn(aid, [x["id"] for x in lst.json()["data"]])
        self.assertEqual(self.get("gm1", f"/api/v1/stock-adjustments/{aid}/").status_code, 200)
        self.assertEqual(self.get("sm1", "/api/v1/stock-adjustments/").status_code, 403)

    # G8 commission: retained at sale (owner 2026-12-25), no approve/pay.
    def test_commission_statement_lifecycle(self):
        # Creating/approving/paying a statement is fenced 410 Gone.
        r = self.post("sm1", "/api/v1/commissions/statements/",
                      {"period_start": "2026-12-01", "period_end": "2026-12-07",
                       "packs_sold": 10, "collected_cash": "50000",
                       "target_packs": 10, "pack_price": "5000"})
        self.assertEqual(r.status_code, 410, r.content)
        self.assertEqual(r.json()["code"], "commission_retained_at_sale")
        # History stays readable; a pre-existing statement cannot be
        # approved/paid either, and non-MD still gets 403 first.
        from api_v1.models import CommissionStatementRecord
        rec = CommissionStatementRecord.objects.create(
            sales_manager_id=self.sm.pk, period_start="2026-12-01",
            period_end="2026-12-07", statement={}, amount_payable=1000,
            created_by_id=self.sm.pk)
        self.assertEqual(self.post("gm1", f"/api/v1/commissions/statements/{rec.pk}/pay/",
                                   {}).status_code, 403)
        self.assertEqual(self.post("gm1", f"/api/v1/commissions/statements/{rec.pk}/approve/",
                                   {}).status_code, 403)
        for action in ("approve", "reject", "pay"):
            r = self.post("md1", f"/api/v1/commissions/statements/{rec.pk}/{action}/", {})
            self.assertEqual(r.status_code, 410, (action, r.content))
            self.assertEqual(r.json()["code"], "commission_retained_at_sale")
        rec.refresh_from_db()
        self.assertEqual(rec.status, "pending")  # untouched history
        lst = self.get("sm1", "/api/v1/commissions/statements/")
        self.assertIn(rec.pk, [x["id"] for x in lst.json()["data"]])

    # G9 devices
    def test_devices_list_and_revoke(self):
        lst = self.get("sm1", "/api/v1/devices/").json()["data"]
        self.assertTrue(any(d["device_id"] == "dev-sm1" for d in lst))
        dev = Device.objects.get(user_id=self.sm.pk, device_id="dev-sm1")
        self.assertEqual(self.post("raw1", f"/api/v1/devices/{dev.pk}/revoke/").status_code, 403)
        r = self.post("sm1", f"/api/v1/devices/{dev.pk}/revoke/")
        self.assertEqual(r.json()["data"]["status"], "signed_out")
        dev.refresh_from_db(); self.assertFalse(dev.is_active)

    # G10 decisions + G11 follow-up
    def test_decisions_and_direct_followup(self):
        self.seed_stage2()
        # warehouse reject (signed with password)
        wh = self.post("md1", "/api/v1/warehouses/", {"name": "Kaduna Warehouse", "state": "Kaduna"})
        self.assertEqual(wh.status_code, 201, wh.content)
        _wid = wh.json()["data"]["id"]
        self.client.put("/api/v1/warehouse-prices/",
                        data='{"maize_price": "8000", "wheat_price": "8500"}',
                        content_type="application/json",
                        HTTP_AUTHORIZATION=f"Bearer {self.tokens['md1']}")
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"warehouse_id": _wid, "warehouse_name": "Kaduna Warehouse", "state": "Kaduna",
                       "material": "maize", "driver_name": "Driver",
                       "driver_phone": "0801", "delivery_name": "Run 1",
                       "supply_to": "Receiver",
                       "supply_to_phone": "0800", "quantity": 10})
        did = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/warehouse-deliveries/{did}/reject/",
                      {"note": "short"})  # signing removed
        self.assertEqual(r.json()["data"]["status"], "rejected")
        # verify with decision=rejected no longer accepts
        r2 = self.post("fin1", "/api/v1/warehouse-deliveries/",
                       {"warehouse_id": _wid, "warehouse_name": "Kaduna Warehouse", "state": "Kaduna",
                        "material": "maize", "driver_name": "Driver",
                        "driver_phone": "0801", "delivery_name": "Run 2",
                        "supply_to": "Receiver",
                        "supply_to_phone": "0800", "quantity": 5})
        did2 = r2.json()["data"]["id"]
        self.assertEqual(self.post("gm1", f"/api/v1/warehouse-deliveries/{did2}/verify/",
                                   {"decision": "rejected", "password": PW}).status_code, 422)
        # direct sale confirm + follow-up payment parent bug
        # MD-set company price locked (owner 2026-12-26).
        from pricing.models import PriceConfig
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit="5000", effective_from="2026-01-01",
            created_by=self.md)
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 2,
                       "buyer_name": "Buyer A", "amount_paid": "6000",
                       "payment_method": "transfer",
                       "payment_status": "partial"})
        self.assertEqual(r.status_code, 201, r.content)
        dsid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/direct-sales/{dsid}/payments/",
                      {"amount": "1500", "method": "transfer"})
        self.assertEqual(r.status_code, 201, r.content)
        sale = self.get("md1", f"/api/v1/direct-sales/{dsid}/").json()["data"]
        self.assertEqual(sale["balance"], "2500.00")
        # No review/approval: legacy confirm/reject change nothing.
        r = self.post("md1", f"/api/v1/direct-sales/{dsid}/confirm/", {})
        self.assertEqual(r.json()["data"]["status"], "completed")
        r = self.post("md1", f"/api/v1/direct-sales/{dsid}/reject/", {})
        self.assertEqual(r.json()["data"]["status"], "completed")
        # Expense: MD records, complete on record, no approval
        # queue; GM cannot record, read or decide.
        self.assertEqual(self.post(
            "gm1", "/api/v1/expenses/",
            {"description": "Fuel", "amount": "5000"}).status_code, 403)
        r = self.post("md1", "/api/v1/expenses/",
                      {"description": "Fuel", "amount": "5000"})
        self.assertEqual(r.status_code, 201, r.content)
        eid = r.json()["data"]["id"]
        self.assertEqual(r.json()["data"]["status"], "approved")
        self.assertEqual(self.post("gm1", f"/api/v1/expenses/{eid}/approve/").status_code, 403)
        # sales dispute resolve (signed)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 4,
                       "recipient": self.sm.pk})
        sid = r.json()["data"]["id"]
        r = self.post("sm1", f"/api/v1/sales-handovers/{sid}/dispute/",
                      {"reason": "short", "password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        # Sarah dispute flow: sender Against -> MD sends to GM ->
        # GM Settle with outcome + note.
        r = self.post("fin1", f"/api/v1/sales-handovers/{sid}/against-return/",
                      {"note": "packs were sent"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("md1", f"/api/v1/sales-handovers/{sid}/send-to-gm/", {})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("gm1", f"/api/v1/sales-handovers/{sid}/settle/",
                      {"note": "counted together"})
        self.assertEqual(r.status_code, 422, r.content)  # outcome required
        r = self.post("gm1", f"/api/v1/sales-handovers/{sid}/settle/",
                      {"outcome": "receiver_keeps",
                       "note": "counted together"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["dispute_stage"], "settled")

    def test_money_handover_confirm_on_full_receipt(self):
        self.seed_stage2()
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"recipient": self.gm.pk, "route": "sales_to_gm",
                       "method": "transfer", "amount": "10000"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/", {"amount": "6000"})
        self.assertEqual(r.json()["data"]["handover_status"], "pending")
        self.assertEqual(self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                                   {"amount": "5000"}).status_code, 422)
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/", {"amount": "4000"})
        self.assertEqual(r.json()["data"]["handover_status"], "confirmed")
        self.assertEqual(r.json()["data"]["received_total"], "10000.00")

    # G12 staff edit/delete
    def test_staff_edit_and_delete_rule(self):
        new = make_user("new1", "sales_manager"); new.role="unassigned"; new.save(update_fields=["role"])
        r = self.client.patch(f"/api/v1/staff/{new.pk}/",
                              data=json.dumps({"full_name": "New Name",
                                               "sales_user_type": "promoter"}),
                              content_type="application/json", **self.hdr("md1"))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["sales_user_type"], "promoter")
        # zero records -> delete ok
        r = self.post("md1", f"/api/v1/staff/{new.pk}/delete/")
        self.assertEqual(r.json()["data"]["status"], "deleted")
        # user with records -> 409 dismiss suggestion
        self.post("raw1", "/api/v1/raw-receipts/",
                  {"material_type": "maize", "supplier": "S", "num_bags": 3})
        r = self.post("md1", f"/api/v1/staff/{self.raw.pk}/delete/")
        self.assertEqual(r.status_code, 409)
        # Permanent role holder cannot be deleted (role workflow required).
        # create with sales_user_type + must_change persisted
        r = self.post("md1", "/api/v1/staff/",
                      {"username": "promo1",
                       "full_name": "Promo One", "sales_user_type": "driver",
                       "password": "promo-temp-pass-1!"})
        self.assertEqual(r.status_code, 201, r.content)
        created = User.objects.get(username="promo1")
        self.assertEqual(created.sales_user_type, "driver")
        self.assertTrue(created.must_change_password)

    # G13 attachment download, QR bound, exports
    def test_attachment_qr_exports(self):
        self.seed_stage2()
        f = SimpleUploadedFile("proof.jpg", b"\xff\xd8\xff\xe0fakejpeg",
                               content_type="image/jpeg")
        r = self.client.post("/api/v1/attachments/", {"file": f}, **self.hdr("sm1"))
        self.assertEqual(r.status_code, 201, r.content)
        aid = r.json()["data"]["id"]
        self.assertEqual(self.get("raw1", f"/api/v1/attachments/{aid}/download/").status_code, 403)
        dl = self.get("sm1", f"/api/v1/attachments/{aid}/download/")
        self.assertEqual(dl.status_code, 200)
        self.assertIn("attachment", dl["Content-Disposition"])
        self.assertEqual(self.get("md1", f"/api/v1/attachments/{aid}/").status_code, 200)
        # QR for bound record synthesized reference
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 2,
                       "unit_price": "5000", "total": "10000", "buyer": "Buyer B"})
        ref = r.json()["data"]["reference"]
        qr = self.client.get(f"/api/v1/receipts/{ref}/")
        self.assertEqual(qr.status_code, 200, qr.content)
        self.assertEqual(qr.json()["data"]["quantity"], 2)
        # real exports
        r = self.post("md1", "/api/v1/exports/", {"report": "sales"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("reported_sale", r.json()["data"]["csv"])
        self.assertIn("Buyer B", r.json()["data"]["csv"])
        eid = r.json()["data"]["id"]
        dl = self.get("md1", f"/api/v1/exports/{eid}/download/")
        self.assertEqual(dl["Content-Type"], "text/csv")
        self.assertEqual(self.post("md1", "/api/v1/exports/",
                                   {"report": "nonsense"}).status_code, 422)
        for report in ("weekly", "production", "deliveries", "money", "expenses"):
            self.assertEqual(self.post("md1", "/api/v1/exports/",
                                       {"report": report}).status_code, 201, report)

    # G14 preferences, updates, master data, must_change, default credit limit
    def test_g14_misc(self):
        self.seed_stage2()
        r = self.client.put("/api/v1/notifications/preferences/",
                            data=json.dumps({"preferences": {"sales": False}}),
                            content_type="application/json", **self.hdr("sm1"))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["data"]["preferences"]["sales"])
        r = self.get("sm1", "/api/v1/notifications/preferences/")
        self.assertFalse(r.json()["data"]["preferences"]["sales"])
        # customer create/update; a customer's own limit no longer
        # exists (Sarah final 2026-12-30): stripped, never enforced.
        r = self.post("sm1", "/api/v1/customers/",
                      {"name": "Credit Buyer", "phone": "0801", "credit_limit": "5000"})
        cid = r.json()["data"]["id"]
        self.assertNotIn("credit_limit", r.json()["data"])
        r = self.client.patch(f"/api/v1/customers/{cid}/",
                              data=json.dumps({"location": "Birnin Kebbi"}),
                              content_type="application/json", **self.hdr("sm1"))
        self.assertEqual(r.json()["data"]["location"], "Birnin Kebbi")
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 2,
                       "unit_price": "5000", "total": "10000", "buyer": "Credit Buyer",
                       "customer_id": cid, "credit_amount": "6000"})
        # Above the customer's old own limit (5000) but no default
        # limit is set here, so the credit sale succeeds.
        self.assertEqual(r.status_code, 201, r.content)
        # master-data create/update (products/pack-sizes MD only;
        # operational names owning role, owner 2026-12-26)
        # Machines removed (owner 2026-12-27): 410, nothing created.
        self.assertEqual(self.post("md1", "/api/v1/machines/",
                                   {"name": "x"}).status_code, 410)
        for path in ("cleaners", "suppliers", "products", "pack-sizes"):
            r = self.post("md1", f"/api/v1/{path}/", {"name": f"Test {path}"})
            self.assertEqual(r.status_code, 201, (path, r.content))
            rid = r.json()["data"]["id"]
            # GM oversight may edit operational names; products/pack-sizes
            # stay MD-only.
            self.assertEqual(self.client.patch(
                f"/api/v1/{path}/{rid}/",
                data=json.dumps({"name": "GM rename"}),
                content_type="application/json",
                **self.hdr("gm1")).status_code,
                403 if path in ("products", "pack-sizes") else 200)
            r = self.client.patch(f"/api/v1/{path}/{rid}/",
                                  data=json.dumps({"name": f"Renamed {path}"}),
                                  content_type="application/json", **self.hdr("md1"))
            self.assertEqual(r.json()["data"]["name"], f"Renamed {path}")
            self.assertEqual(self.post("sm1", f"/api/v1/{path}/",
                                       {"name": "x"}).status_code, 403)
        # team + warehouse update
        r = self.post("sm1", "/api/v1/team-members/",
                      {"name": "Team One", "channel": "promoter"})
        tid = r.json()["data"]["id"]
        r = self.client.patch(f"/api/v1/team-members/{tid}/",
                              data=json.dumps({"status": "inactive", "phone": "0802"}),
                              content_type="application/json", **self.hdr("sm1"))
        self.assertEqual(r.json()["data"]["status"], "inactive")
        self.assertEqual(self.post("gm1", "/api/v1/warehouses/",
                                   {"name": "GM Warehouse"}).status_code, 403)
        self.assertIsInstance(self.get("md1", "/api/v1/warehouses/")
                              .json()["data"], list)
        # customer balances computed
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "pack_size_kg": "10", "packs": 1,
                   "unit_price": "5000", "total": "5000", "buyer": "Credit Buyer"})
        bal = self.get("sm1", "/api/v1/customers/balances/").json()["data"]
        row = [c for c in bal["balances"] if c["name"] == "Credit Buyer"][0]
        # 10000 (sale above, now allowed) + 5000 = 15000 owed.
        self.assertEqual(row["outstanding_balance"], "15000.00")
        # must_change_password cleared on change
        self.sm.must_change_password = True; self.sm.save()
        r = self.post("sm1", "/api/v1/auth/password/change/",
                      {"current_password": PW, "new_password": "NewPass123!"})
        self.assertEqual(r.status_code, 200, r.content)
        self.sm.refresh_from_db()
        self.assertFalse(self.sm.must_change_password)

    def test_website_decisions_page_role_gate(self):
        self.assertEqual(self.client.get("/decisions/").status_code, 302)
        from accounts.session_security import session_fingerprint
        session = self.client.session
        session["user_id"] = self.md.pk; session["user_role"] = "md"
        session["password_fingerprint"] = session_fingerprint(self.md)
        session["user_name"] = self.md.full_name; session.save()
        r = self.client.get("/decisions/")
        self.assertEqual(r.status_code, 200, r.content[:500])
        self.assertContains(r, "Decisions")
        session["user_id"] = self.sm.pk; session["user_role"] = "sales_manager"
        session["password_fingerprint"] = session_fingerprint(self.sm)
        session.save()
        self.assertEqual(self.client.get("/decisions/").status_code, 403)

    # App-called alias paths (native app v2 V2 object)
    def test_app_alias_paths(self):
        body = {"sm_id": self.sm.pk, "period_start": "2026-12-01",
                "period_end": "2026-12-07", "amount": "999999"}
        # Commission approve/pay aliases are retired: retained at sale.
        for path in ("/api/v1/commissions/pay/", "/api/v1/commissions/approve/"):
            r = self.post("md1", path, body)
            self.assertEqual(r.status_code, 410, (path, r.content))
            self.assertEqual(r.json()["code"], "commission_retained_at_sale")
        # Expense decision alias is a no-op: expenses are complete
        # on record, so approve/reject change nothing.
        from pricing.models import OperationalExpense
        eid = OperationalExpense.objects.create(
            description="Fuel", amount="1000", date="2026-12-01",
            recorded_by=self.md, status="pending").pk
        self.assertEqual(self.post("md1", f"/api/v1/expenses/{eid}/decision/",
                                   {"decision": "maybe"}).status_code, 422)
        for decision in ("approve", "reject"):
            r = self.post("md1", f"/api/v1/expenses/{eid}/decision/",
                          {"decision": decision, "note": "ok"})
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(r.json()["data"]["status"], "approved")
            self.assertFalse(r.json()["data"]["decision_required"])
        self.assertEqual(self.post(
            "gm1", f"/api/v1/expenses/{eid}/decision/",
            {"decision": "approve"}).status_code, 403)
        # staff edit via POST + delete via DELETE (zero records only)
        r = self.post("md1", f"/api/v1/staff/{self.prod.pk}/",
                      {"full_name": "Prod Renamed", "username": "prod1",
                       "role": "production_officer"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["full_name"], "Prod Renamed")
        spare = make_user("spare1", "production"); spare.role="unassigned"; spare.save(update_fields=["role"])
        r = self.client.delete(f"/api/v1/staff/{spare.pk}/", **self.hdr("md1"))
        self.assertEqual(r.json()["data"]["status"], "deleted")
        # device revoke via DELETE
        dev = Device.objects.get(user_id=self.sm.pk, device_id="dev-sm1")
        r = self.client.delete(f"/api/v1/devices/{dev.pk}/", **self.hdr("sm1"))
        self.assertEqual(r.json()["data"]["status"], "signed_out")
        dev.refresh_from_db(); self.assertFalse(dev.is_active)
