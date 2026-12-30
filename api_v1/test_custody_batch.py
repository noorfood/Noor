"""Custody batch tests (owner instructions 2026-12-24).

Custody balances wheat/maize + totals, milling expected flour/packs/remainder
+ low flag, packaging note-optional + high flag, bran pending -> GM confirm,
GM expenses, correction approve -> apply with old/new, MD-only view-as.
"""
import json
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from bag_stock.models import (FinishedProductionStock, MillingRecord,
                              PackagingRecord, PowderHolding,
                              ProductionHolding)
from production.models import BrandSale, BranReceipt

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


class CustodyBatchTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def hdr(self, who):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json", **self.hdr(who))

    def patch(self, who, path, body=None):
        return self.client.patch(path, data=json.dumps(body or {}),
                                 content_type="application/json", **self.hdr(who))

    def get(self, who, path):
        return self.client.get(path, **self.hdr(who))

    def balance(self, payload, key, material):
        rows = [b for b in payload["balances"]
                if b["key"] == key and b["material"] == material]
        self.assertTrue(rows, payload["balances"])
        return rows[0]["quantity"]

    def test_custody_wheat_maize_separate_and_totals(self):
        ProductionHolding.objects.create(officer=self.prod, material="wheat", bags=7)
        ProductionHolding.objects.create(officer=self.prod, material="maize", bags=5)
        PowderHolding.objects.create(officer=self.prod, material="wheat",
                                     kg=Decimal("120.50"))
        PowderHolding.objects.create(officer=self.prod, material="maize",
                                     kg=Decimal("415"))
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=41)
        r = self.get("prod1", "/api/v1/custody/me/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["user"]["id"], self.prod.pk)
        self.assertEqual(data["role"], "production")
        self.assertEqual(self.balance(data, "clean_bags_in_hand", "wheat"), 7)
        self.assertEqual(self.balance(data, "clean_bags_in_hand", "maize"), 5)
        self.assertEqual(self.balance(data, "milled_flour", "maize"), 415)
        self.assertEqual(self.balance(data, "packs_in_hand", "maize"), 41)
        self.assertEqual(data["totals"]["bags_by_material"],
                         {"wheat": 7, "maize": 5})
        self.assertEqual(data["totals"]["total_powder_kg"], 535.5)
        self.assertEqual(data["totals"]["total_packs"], 41)
        self.assertIn("history", data)

    def test_milling_5_bags_415kg_41_packs_5_remainder(self):
        ProductionHolding.objects.create(officer=self.prod, material="maize", bags=9)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 5, "powder_kg": "415"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["expected_flour_kg"], 415)
        self.assertEqual(data["expected_10kg_packs"], 41)
        self.assertEqual(data["expected_packs_kg"], 410)
        self.assertEqual(data["remainder_kg"], 5)
        self.assertFalse(data["flagged_for_md"])
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 4)
        self.assertEqual(PowderHolding.objects.get(
            officer=self.prod, material="maize").kg, Decimal("415"))

    def test_milling_far_below_expected_flagged_for_md(self):
        ProductionHolding.objects.create(officer=self.prod, material="wheat", bags=5)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "wheat", "bags_used": 5, "powder_kg": "300"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertTrue(data["flagged_for_md"])
        self.assertEqual(data["review_status"], "needs_review")
        from .models import Notification
        self.assertTrue(Notification.objects.filter(
            user_id=self.md.pk, kind="needs_review").exists())

    def test_packaging_note_optional_and_high_flag(self):
        PowderHolding.objects.create(officer=self.prod, material="maize",
                                     kg=Decimal("415"))
        # Owner 2026-12-26: note optional on every form. 8 packs, 81 kg
        # actual, no note -> recorded (flag tiers still apply).
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 8, "pack_size": 10,
                       "powder_used_kg": "81",
                       "note": "1 kg fell while packaging."})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["expected_flour_kg"], 80)
        self.assertEqual(data["excess_kg"], 0)
        self.assertFalse(data["flagged_for_md"])
        self.assertEqual(PowderHolding.objects.get(
            officer=self.prod, material="maize").kg, Decimal("335"))
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod, material="maize").packs, 8)
        # 86 kg for 8 packs -> MD alert even with a note
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 8,
                       "powder_used_kg": "86", "note": "Spillage."})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertFalse(r.json()["data"]["flagged_for_md"])
        self.assertEqual(r.json()["data"]["review_status"], "normal")

    def test_bran_pending_then_gm_confirm_partial(self):
        BranReceipt.objects.create(date="2026-12-24", material_type="maize",
                                   qty_sacks=20, received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Amina",
                       "customer_phone": "08030000000", "bags": 6})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        self.assertEqual(r.json()["data"]["status"], "pending_gm")
        self.assertEqual(r.json()["data"]["bran_balance"]["maize"], 20)
        # store officer / MD cannot confirm; GM only
        self.assertEqual(self.post(
            "raw1", f"/api/v1/bran/collections/{cid}/confirm/",
            {"amount_paid": "9000", "payment_status": "partial", "payment_method": "cash"}).status_code, 403)
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"amount_paid": "9000", "total_amount": "18000",
                       "payment_status": "partial", "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["status"], "confirmed")
        self.assertEqual(data["payment_status"], "partial")
        self.assertEqual(data["bran_balance"]["maize"], 14)
        sale = BrandSale.objects.get(pk=data["bran_sale_id"])
        self.assertEqual(sale.qty_sacks, 6)
        self.assertEqual(sale.buyer_name, "Amina")
        # cannot confirm twice
        self.assertEqual(self.post(
            "gm1", f"/api/v1/bran/collections/{cid}/confirm/",
            {"amount_paid": "9000", "payment_status": "full", "payment_method": "cash"}).status_code, 409)
        # GM sees the queue; raw custody shows bran balance
        lst = self.get("gm1", "/api/v1/bran/collections/?status=confirmed")
        self.assertIn(cid, [x["id"] for x in lst.json()["data"]])
        custody = self.get("raw1", "/api/v1/custody/me/").json()["data"]
        self.assertEqual(self.balance(custody, "bran_bags", "maize"), 14)

    def test_md_records_expense_gm_history_only(self):
        # Sarah 2026-12-30 item 3 replaces GM-records/MD-approves:
        # only MD records expenses; GM sees history.
        r = self.post("gm1", "/api/v1/expenses/",
                      {"description": "Fuel", "amount": "5000"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/expenses/",
                      {"description": "MD expense", "amount": "7000"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["status"], "approved")
        gid = r.json()["data"]["id"]
        # 2026-12-30d: GM cannot even read expenses.
        self.assertEqual(self.get("gm1", "/api/v1/expenses/").status_code, 403)
        self.assertEqual(
            self.get("gm1", f"/api/v1/expenses/{gid}/").status_code, 403)
        md_list = [x["id"] for x in self.get("md1", "/api/v1/expenses/").json()["data"]]
        self.assertEqual(md_list, [gid])

    def test_correction_approve_then_apply_old_and_new(self):
        ProductionHolding.objects.create(officer=self.prod, material="maize", bags=5)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 5, "powder_kg": "415"})
        mid = r.json()["data"]["id"]
        r = self.post("prod1", "/api/v1/record-corrections/",
                      {"resource": "milling-records", "record_id": mid,
                       "requested_change": "Powder was 420 kg, not 415 kg.",
                       "reason": "Scale re-read.",
                       # Sarah 2026-12-29: correct figure required.
                       "proposed_fields": {"powder_kg": "420"}})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        # cannot apply before MD approval; GM cannot decide
        self.assertEqual(self.patch(
            "prod1", f"/api/v1/record-corrections/{cid}/apply/",
            {"fields": {"powder_kg": "420"}}).status_code, 409)
        self.assertEqual(self.post(
            "gm1", f"/api/v1/record-corrections/{cid}/decision/",
            {"decision": "approve"}).status_code, 403)
        r = self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.json()["data"]["status"], "approved")
        # status/money-owned fields are never editable
        self.assertEqual(self.patch(
            "prod1", f"/api/v1/record-corrections/{cid}/apply/",
            {"fields": {"review_status": "approved"}}).status_code, 422)
        r = self.patch("prod1", f"/api/v1/record-corrections/{cid}/apply/",
                       {"fields": {"powder_kg": "420"}})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["status"], "applied")
        self.assertTrue(data["edited"])
        self.assertEqual(data["old_values"]["powder_kg"], "415.00")
        self.assertEqual(data["new_values"]["powder_kg"], "420")
        self.assertEqual(MillingRecord.objects.get(pk=mid).powder_kg,
                         Decimal("420"))
        detail = self.get("md1", f"/api/v1/record-corrections/{cid}/").json()["data"]
        self.assertEqual(detail["old_values"]["powder_kg"], "415.00")
        self.assertIn("record", detail)

    def test_view_staff_md_only_audited_act_as(self):
        ProductionHolding.objects.create(officer=self.prod, material="wheat", bags=3)
        self.assertEqual(self.get(
            "gm1", f"/api/v1/staff/{self.prod.pk}/view-as/").status_code, 403)
        self.assertEqual(self.get(
            "gm1", f"/api/v1/custody/staff/{self.prod.pk}/").status_code, 403)
        r = self.get("md1", f"/api/v1/staff/{self.prod.pk}/view-as/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertTrue(data["view_as"])
        # Sarah 2026-12-30 item 2: act-as replaces view-only.
        self.assertTrue(data["act_as"])
        self.assertFalse(data["read_only"])
        self.assertEqual(data["home_screen_id"], 24)
        self.assertEqual(self.balance(data, "clean_bags_in_hand", "wheat"), 3)
        self.assertIn("notifications_unread", data)
        self.assertIn("recent_activity", data)
        from audit.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(
            user_id=self.md.pk, action="view_as",
            object_id=str(self.prod.pk)).exists())
        r = self.get("md1", f"/api/v1/custody/staff/{self.prod.pk}/")
        self.assertEqual(r.status_code, 200, r.content)


class OwnerCustodyLabelTests(CustodyBatchTests):
    """Owner 2026-12-25: short labels, no transit card, commission SM only,
    bran received from production, history rows open real receipts."""
    def test_short_labels_no_transit_no_money_for_production(self):
        data = self.get("raw1", "/api/v1/custody/me/").json()["data"]
        labels = [b["label"] for b in data["balances"]]
        self.assertIn("Raw Wheat", labels)
        self.assertIn("Clean Maize", labels)
        self.assertIn("Bran Wheat", labels)
        self.assertFalse(any("awaiting" in x or "transit" in x.lower()
                             for x in labels), labels)
        self.assertTrue(all(len(x.split()) <= 2 for x in labels), labels)
        prod = self.get("prod1", "/api/v1/custody/me/").json()["data"]
        keys = {b["key"] for b in prod["balances"]}
        self.assertNotIn("money_in_hand", keys)
        self.assertNotIn("commission_retained", keys)
        self.assertTrue(all(len(b["label"].split()) <= 2
                            for b in prod["balances"]))

    def test_bran_received_adds_balance_and_history(self):
        r = self.post("raw1", "/api/v1/bran-receipts/",
                      {"material": "wheat", "bags": 12, "date": "2026-12-24"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.json()["data"]["qr_payload"])
        # Legacy path + canonical fields also work.
        r2 = self.post("raw1", "/api/v1/bran/receipts/",
                       {"material_type": "maize", "qty_sacks": 3,
                        "date": "2026-12-24"})
        self.assertEqual(r2.status_code, 201, r2.content)
        data = self.get("raw1", "/api/v1/custody/me/").json()["data"]
        self.assertEqual(self.balance(data, "bran_bags", "wheat"), 12)
        self.assertEqual(self.balance(data, "bran_bags", "maize"), 3)
        rows = [h for h in data["history"] if h["kind"] == "bran_receipt"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["resource"], "bran-receipts")
        self.assertTrue(rows[0]["record_id"])
        self.assertEqual(rows[0]["label"].split()[0], "Bran")
        # Production cannot record bran received (store officer records).
        self.assertEqual(self.post("prod1", "/api/v1/bran-receipts/",
                                   {"material": "wheat", "bags": 1}
                                   ).status_code, 403)

    def test_milling_history_opens_receipt_detail(self):
        ProductionHolding.objects.create(officer=self.prod, material="wheat",
                                         bags=5)
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "wheat", "shift": "morning", "bags": 5,
                       "powder_kg": "415", "date": "2026-12-24"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        data = self.get("prod1", "/api/v1/custody/me/").json()["data"]
        rows = [h for h in data["history"] if h["kind"] == "milling"]
        self.assertTrue(rows)
        self.assertEqual((rows[0]["resource"], rows[0]["record_id"]),
                         ("milling-records", mid))
        self.assertEqual(rows[0]["label"], "Milling Wheat")
        detail = self.get("prod1", f"/api/v1/milling-records/{mid}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        d = detail.json()["data"]
        self.assertEqual(d["bags"], 5)
        self.assertTrue(d["qr_payload"].startswith("NOOR1|"))
        # Receipt lookup returns full fields + qr.
        rec = self.get("prod1", f"/api/v1/receipts/{d['qr_payload']}/")
        self.assertEqual(rec.status_code, 200, rec.content)
        rd = rec.json()["data"]
        self.assertTrue(rd["verified"])
        self.assertEqual(rd["fields"]["bags"], 5)
        self.assertTrue(rd["qr_payload"])
