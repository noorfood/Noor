"""Role enforcement (owner 2026-12-25): only MD does MD tasks, no role
performs another role's tasks, MD does not submit operational records,
notification text never carries raw api: references."""
import json

from django.test import TestCase

from accounts.models import User
from api_v1.models import Notification
from api_v1.notifications import notify_event
from pricing.models import OperationalExpense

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


class RoleEnforcementTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}
        # Stage 2 opening stock fixture.
        from bag_stock.models import (BagPosition as _BP,
            FinishedProductionStock as _FPS, FinishedStoreStock as _FSS,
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
            for _u in (getattr(self, "sm", None), getattr(self, "gm", None),
                       getattr(self, "sm2", None)):
                if _u is not None:
                    _SMS.objects.update_or_create(officer=_u, material=_m,
                        pack_size_kg=10, defaults={"packs": 10000})
            if getattr(self, "prod", None) is not None:
                _FPS.objects.update_or_create(officer=self.prod,
                    material=_m, pack_size_kg=10,
                    defaults={"packs": 10000})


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

    def get(self, who, path):
        return self.client.get(path, **self.hdr(who))

    def test_non_md_cannot_create_or_reset_staff(self):
        for who in ("gm1", "prod1", "raw1", "sm1", "fin1"):
            r = self.post(who, "/api/v1/staff/", {
                "username": f"new_{who}", "full_name": "New Person",
                "role": "production_officer", "password": "TempPass123!"})
            self.assertEqual(r.status_code, 403, (who, r.content))
            r = self.post(who, f"/api/v1/staff/{self.prod.pk}/reset-password/",
                          {"password": "TempPass123!"})
            self.assertEqual(r.status_code, 403, (who, r.content))
            r = self.post(who, f"/api/v1/staff/{self.prod.pk}/suspend/")
            self.assertEqual(r.status_code, 403, (who, r.content))
        self.assertFalse(User.objects.filter(username="new_gm1").exists())
        # Staff list itself is MD-only; GM oversight does not open it.
        self.assertEqual(self.get("gm1", "/api/v1/staff/").status_code, 403)
        self.assertEqual(self.get("prod1", "/api/v1/staff/").status_code, 403)
        self.assertEqual(self.get("md1", "/api/v1/staff/").status_code, 200)

    def test_production_cannot_approve_commission_or_expense(self):
        exp = OperationalExpense.objects.create(
            date="2026-12-25", description="Fuel", amount=5000,
            recorded_by=self.gm)
        for who in ("prod1", "gm1", "raw1", "sm1"):
            r = self.post(who, f"/api/v1/expenses/{exp.pk}/decision/",
                          {"decision": "approve"})
            self.assertEqual(r.status_code, 403, (who, r.content))
            r = self.post(who, "/api/v1/commissions/approve/",
                          {"sm_id": self.sm.pk,
                           "period_start": "2026-12-01",
                           "period_end": "2026-12-31"})
            self.assertEqual(r.status_code, 403, (who, r.content))
            r = self.post(who, "/api/v1/commissions/pay/",
                          {"sm_id": self.sm.pk,
                           "period_start": "2026-12-01",
                           "period_end": "2026-12-31"})
            self.assertEqual(r.status_code, 403, (who, r.content))
        exp.refresh_from_db()
        # Complete on record; non-MD decision attempts changed nothing.
        self.assertEqual(exp.status, "approved")

    def test_gm_cannot_view_as_or_staff_create_md_only_areas(self):
        self.assertEqual(
            self.get("gm1", f"/api/v1/staff/{self.prod.pk}/view-as/").status_code,
            403)
        self.assertEqual(
            self.get("gm1", f"/api/v1/custody/staff/{self.prod.pk}/").status_code,
            403)
        self.assertEqual(self.get("gm1", "/api/v1/audit/").status_code, 403)
        self.assertEqual(self.get("gm1", "/api/v1/decisions/").status_code, 403)
        self.assertEqual(
            self.get("md1", f"/api/v1/staff/{self.prod.pk}/view-as/").status_code,
            200)

    def test_md_cannot_submit_operational_records(self):
        r = self.post("md1", "/api/v1/milling-records/",
                      {"material": "wheat", "bags_used": 5, "powder_kg": 415})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/packaging-records/",
                      {"material": "wheat", "packs": 8, "pack_size_kg": 10,
                       "powder_used_kg": 80})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/bran/collections/",
                      {"material": "wheat", "customer_name": "A",
                       "customer_phone": "0800", "bags": 2})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/direct-sales/",
                      {"material_type": "wheat", "qty_sold": 1})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/reported-sales/",
                      {"material": "wheat", "packs": 1,
                       "credit_override": True})
        self.assertEqual(r.status_code, 403, r.content)

    def test_cross_role_custody_actions_blocked(self):
        # Raw store cannot confirm bran (GM task).
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "wheat", "customer_name": "A",
                       "customer_phone": "0800", "bags": 2})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.post("raw1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"amount_paid": 1000, "payment_status": "full"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"amount_paid": 1000, "payment_status": "full"})
        self.assertEqual(r.status_code, 403, r.content)
        # SM cannot create finished handover (production task).
        r = self.post("sm1", "/api/v1/finished-handovers/",
                      {"material": "wheat", "packs": 5, "pack_size_kg": 10,
                       "recipient": self.fin.pk})
        self.assertEqual(r.status_code, 403, r.content)
        # Production cannot create sales handover (finished store task).
        r = self.post("prod1", "/api/v1/sales-handovers/",
                      {"material": "wheat", "packs": 5, "pack_size_kg": 10,
                       "recipient": self.sm.pk})
        self.assertEqual(r.status_code, 403, r.content)
        # GM cannot mill; raw cannot direct-sell.
        r = self.post("gm1", "/api/v1/milling-records/",
                      {"material": "wheat", "bags_used": 5, "powder_kg": 415})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("raw1", "/api/v1/direct-sales/",
                      {"material_type": "wheat", "qty_sold": 1})
        self.assertEqual(r.status_code, 403, r.content)

    def test_notification_body_has_no_raw_api_reference(self):
        # Stage 3: staff_changed goes to the person changed (receiver),
        # never self-notifies the MD actor.
        rows = notify_event("staff_changed", actor=self.md, sender=self.md,
                            receiver=self.prod,
                            reference=f"api:staff:{self.prod.pk}")
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("api:", row.title)
            self.assertNotIn("api:", row.body)
            self.assertNotIn("Reference:", row.body)
            # Structured reference is kept for deep-linking only.
            self.assertEqual(row.reference, f"api:staff:{self.prod.pk}")
        # Even a caller-supplied body carrying raw code is cleaned.
        rows = notify_event(
            "staff_changed", actor=self.md, sender=self.md,
            receiver=self.prod,
            reference="api:staff:99", dedupe_suffix="x",
            body="A staff record changed. Reference: api:staff:99.")
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("api:", row.body)
        self.assertFalse(Notification.objects.filter(body__contains="api:").exists())
