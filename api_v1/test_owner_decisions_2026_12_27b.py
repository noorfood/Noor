"""Owner decisions 2026-12-27 (second round).

1. Packaging tier removed: flour locked packs x size, always normal.
2. Machine name list removed: machines endpoints plain 410, no creation.
3. A permanent role holder may cover another role, keeps own role
   access, acts for covered role under own name; balances/pending
   move to cover and return on end, own balances/pending preserved.
"""
import json
from datetime import date

from django.test import TestCase

from api_v1.models import ApiRecord
from bag_stock.models import (FinishedProductionStock, PackagingRecord,
                              PowderHolding, SalesGoodsHandover,
                              SalesManagerStock)
from masterdata.models import MasterRecord
from .test_stage2_server import make_user, PW


class OwnerDecisionsBTests(TestCase):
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
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def call(self, who, method, path, body=None):
        fn = getattr(self.client, method.lower())
        kw = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}
        if method in ("POST", "PATCH", "PUT"):
            kw.update(data=json.dumps(body or {}),
                      content_type="application/json")
        return fn(path, **kw)

    def opening(self, staff, balance_type, qty, material="maize"):
        r = self.call("md1", "POST", "/api/v1/opening-balances/",
                      {"staff_id": staff.pk, "balance_type": balance_type,
                       "material": material, "quantity": qty})
        self.assertEqual(r.status_code, 201, r.content)

    def test_machines_endpoints_410_nothing_created(self):
        for who, method, path in (
                ("prod1", "GET", "/api/v1/machines/"),
                ("prod1", "POST", "/api/v1/machines/"),
                ("md1", "POST", "/api/v1/machines/"),
                ("gm1", "PATCH", "/api/v1/machines/1/"),
                ("raw1", "POST", "/api/v1/machines/")):
            r = self.call(who, method, path, {"name": "Mill Two"})
            self.assertEqual(r.status_code, 410, (who, method, r.content))
            self.assertEqual(r.json()["code"], "machines_removed")
            self.assertIn("no machine", r.json()["message"].lower())
        self.assertFalse(ApiRecord.objects.filter(kind="machines").exists())
        self.assertFalse(MasterRecord.objects.filter(kind="machine").exists())

    def test_packaging_always_normal_including_legacy_flagged(self):
        PowderHolding.objects.create(officer=self.prod, material="maize",
                                     kg=500)
        r = self.call("prod1", "POST", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 8, "pack_size_kg": 10,
                       "powder_used_kg": 999, "note": "x"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["flag_level"], "normal")
        self.assertFalse(data["flagged_for_gm"])
        self.assertFalse(data["flagged_for_md"])
        self.assertEqual(data["review_status"], "normal")
        rec = PackagingRecord.objects.get(pk=data["id"])
        self.assertEqual(str(rec.powder_used_kg), "80.00")
        # Legacy row flagged under the old tier reads normal everywhere.
        rec.review_status = "needs_review"
        rec.review_note = "[critical] old tier"
        rec.save(update_fields=["review_status", "review_note"])
        r = self.call("prod1", "GET", f"/api/v1/packaging-records/{rec.pk}/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(
            (data["flag_level"], data["review_status"],
             data["flagged_for_gm"], data["flagged_for_md"]),
            ("normal", "normal", False, False))
        r = self.call("gm1", "GET",
                      f"/api/v1/packaging-records/{rec.pk}/review-status/")
        self.assertEqual(r.json()["data"]["review_status"], "normal")
        r = self.call("gm1", "POST",
                      f"/api/v1/packaging-records/{rec.pk}/review/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        rec.refresh_from_db()
        self.assertEqual(rec.review_status, "normal")

    def test_holder_covers_another_role_keeps_own_and_returns(self):
        # SM holds 6 packs; production holds own 4 production packs.
        self.opening(self.sm, "packs", 6)
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=4)
        pending = SalesGoodsHandover.objects.create(
            sent_by=self.fin, recipient=self.sm, material="maize",
            packs=3, status="pending", date=date.today(), pack_size_kg=10)
        # Production (permanent holder) covers Sales Manager.
        r = self.call("md1", "POST", "/api/v1/roles/cover/",
                      {"role": "sales_manager",
                       "cover_staff_id": self.prod.pk,
                       "reason": "SM absent"})
        self.assertEqual(r.status_code, 201, r.content)
        cover_id = r.json()["data"]["id"]
        self.assertEqual(r.json()["data"]["permanent_role"], "production")
        self.assertEqual(r.json()["data"]["cover_role"], "sales_manager")
        # Covered balances + pending moved to cover under own name;
        # holder blocked; own production balance untouched.
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.prod, material="maize").packs, 6)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 0)
        pending.refresh_from_db()
        self.assertEqual(pending.recipient_id, self.prod.pk)
        self.tokens["prod1"] = self.login("prod1")
        r = self.call("prod1", "GET", "/api/v1/auth/me/")
        data = r.json()["data"]
        self.assertEqual(data["permanent_role"], "production")
        self.assertEqual(data["cover_role"], "sales_manager")
        self.assertEqual(set(data["roles"]),
                         {"production", "sales_manager"})
        # Own role endpoint still works, covered role endpoint works.
        r = self.call("prod1", "GET", "/api/v1/milling-records/")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.call("prod1", "GET", "/api/v1/reported-sales/")
        self.assertEqual(r.status_code, 200, r.content)
        # Custody for each role.
        r = self.call("prod1", "GET", "/api/v1/custody/me/?role=production")
        self.assertEqual(r.json()["data"]["role"], "production")
        r = self.call("prod1", "GET",
                      "/api/v1/custody/me/?role=sales_manager")
        self.assertEqual(r.json()["data"]["role"], "sales_manager")
        packs = [b for b in r.json()["data"]["balances"]
                 if b["key"] == "packs_in_hand"
                 and b["material"] == "maize"]
        self.assertEqual(packs[0]["quantity"], 6)
        # Absent holder cannot act in covered role.
        r = self.call("sm1", "GET", "/api/v1/reported-sales/")
        self.assertIn(r.status_code, (401, 403), r.content)
        # End cover: balances + pending return, own role remains.
        r = self.call("md1", "POST", f"/api/v1/roles/cover/{cover_id}/end/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 6)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.prod, material="maize").packs, 0)
        self.assertEqual(FinishedProductionStock.objects.get(
            officer=self.prod, material="maize").packs, 4)
        pending.refresh_from_db()
        self.assertEqual(pending.recipient_id, self.sm.pk)
        self.tokens["prod1"] = self.login("prod1")
        r = self.call("prod1", "GET", "/api/v1/auth/me/")
        self.assertEqual(r.json()["data"]["roles"], ["production"])
        r = self.call("prod1", "GET", "/api/v1/reported-sales/")
        self.assertEqual(r.status_code, 403, r.content)
        self.tokens["sm1"] = self.login("sm1")
        r = self.call("sm1", "GET", "/api/v1/auth/me/")
        self.assertEqual(r.json()["data"]["role"], "sales_manager")
