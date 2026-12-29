"""Owner 2026-12-27: no signing, sync/expense, packaging, staff roles."""
import json
from datetime import date
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from bag_stock.models import (FinishedHandover,
                              FinishedProductionStock, PackagingRecord,
                              PowderHolding, ProductionHolding)
from pricing.models import OperationalExpense

from .models import IdempotencyRecord, Notification
from .notifications import notify_event
from .test_handover_workflow import PW, make_user


class OwnerServerTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def call(self, who, method, path, body=None, **kw):
        fn = getattr(self.client, method.lower())
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}
        headers.update(kw)
        if method == "GET":
            return fn(path, **headers)
        return fn(path, data=json.dumps(body or {}),
                  content_type="application/json", **headers)

    def test_accept_and_opening_balance_need_no_signing(self):
        # Sender really holds the packs (no phantom stock).
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10, packs=2)
        h = FinishedHandover.objects.create(
            sent_by=self.prod, recipient=self.fin, material="maize",
            packs=2, pack_size_kg=10, date=date.today(), status="pending")
        # Wrong legacy PIN is ignored, not verified.
        r = self.call("fin1", "POST",
                      f"/api/v1/finished-handovers/{h.pk}/accept/",
                      {"pin": "0000", "signature": "bad"})
        self.assertEqual(r.status_code, 200, r.content)
        h.refresh_from_db(); self.assertIn(h.status, ("accepted", "received"))
        # Retry is idempotent success, no duplicate custody/event conflict.
        r = self.call("fin1", "POST",
                      f"/api/v1/finished-handovers/{h.pk}/accept/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["data"].get("idempotent"))
        r = self.call("md1", "POST", "/api/v1/opening-balances/",
                      {"staff_id": self.sm.pk, "balance_type": "packs",
                       "material": "maize", "quantity": 3})
        self.assertEqual(r.status_code, 201, r.content)

    def test_md_approves_own_legacy_expense_immediately_and_retry(self):
        e = OperationalExpense.objects.create(
            date=date.today(), description="Automated sacks", amount=1000,
            recorded_by=self.md, status="pending")
        r = self.call("md1", "POST", f"/api/v1/expenses/{e.pk}/approve/", {})
        self.assertEqual(r.status_code, 200, r.content)
        e.refresh_from_db(); self.assertEqual(e.status, "approved")
        r = self.call("md1", "POST", f"/api/v1/expenses/{e.pk}/approve/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["data"].get("idempotent"))

    def test_sync_failed_key_and_keep_mine_redispatch(self):
        e = OperationalExpense.objects.create(
            date=date.today(), description="Fuel", amount=1000,
            recorded_by=self.gm, status="rejected")
        # Stored failure from old build must not poison the retry.
        IdempotencyRecord.objects.create(
            user_id=self.md.pk, key="exp-decision-1", method="POST",
            path=f"/api/v1/expenses/{e.pk}/approve/", body_hash="old",
            status_code=403, response={"code": "forbidden_role"})
        item = {"client_id": "c1", "idempotency_key": "exp-decision-1",
                "method": "POST",
                "endpoint": f"/api/v1/expenses/{e.pk}/approve/",
                "body": {"resolution": "keep_mine"}}
        r = self.call("md1", "POST", "/api/v1/sync/", {"items": [item]})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["results"][0]["status"], "accepted")
        e.refresh_from_db(); self.assertEqual(e.status, "approved")
        # Exact replay duplicates safely, decision not lost/duplicated.
        r = self.call("md1", "POST", "/api/v1/sync/", {"items": [item]})
        self.assertEqual(r.json()["data"]["results"][0]["status"], "duplicate")
        self.assertEqual(OperationalExpense.objects.filter(pk=e.pk).count(), 1)

    def test_milling_machine_ignored_packaging_flour_locked(self):
        ProductionHolding.objects.create(
            officer=self.prod, material="maize", bags=2)
        PowderHolding.objects.create(
            officer=self.prod, material="maize", kg=Decimal("200"))
        r = self.call("prod1", "POST", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 1,
                       "powder_kg": 83, "machine": "Old Machine"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertNotIn("machine", r.json()["data"])
        r = self.call("prod1", "POST", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 8, "pack_size_kg": 10,
                       "powder_used_kg": 999, "flour_used_kg": 999})
        self.assertEqual(r.status_code, 201, r.content)
        rec = PackagingRecord.objects.latest("id")
        self.assertEqual(rec.powder_used_kg, Decimal("80.00"))
        self.assertEqual(rec.review_status, "normal")
        self.assertEqual(Notification.objects.filter(
            kind="needs_review", reference__contains="packaging").count(), 0)

    def test_notifications_actor_and_generic_duplicates_removed(self):
        rows = notify_event(
            "needs_review", actor=self.prod, sender=self.prod,
            receiver=self.prod, extra_roles=("md",),
            reference="api:milling-records:9", dedupe_suffix="low",
            payload={"resource": "milling-records", "record_id": 9})
        self.assertEqual([r.user_id for r in rows], [self.md.pk])
        self.assertEqual(rows[0].title, "Milling needs review")
        self.assertEqual(rows[0].screen, "milling_detail")
        self.assertEqual(rows[0].deep_link, "noor://milling-records/9")
        self.assertEqual(notify_event(
            "security_alert", actor=self.md, sender=self.md,
            receiver=self.sm, extra_roles=("md",),
            reference="api:staff:1", dedupe_suffix="password_reset",
            payload={"action": "password_reset"}), [])

    def test_add_staff_vacant_only_never_md_unassigned_and_cover_existing(self):
        # All six roles occupied in setUp: no role -> unassigned staff.
        r = self.call("md1", "POST", "/api/v1/staff/",
                      {"username": "pool1", "full_name": "Pool One",
                       "password": "TempPass123!"})
        self.assertEqual(r.status_code, 201, r.content)
        pool = User.objects.get(username="pool1")
        self.assertEqual(pool.role, "unassigned")
        # MD never assignable from Add Staff, occupied role refused.
        for role, code in (("md", "md_not_assignable"),
                           ("sales_manager", "role_occupied")):
            r = self.call("md1", "POST", "/api/v1/staff/",
                          {"username": f"x{role}", "full_name": "X",
                           "role": role, "password": "TempPass123!"})
            self.assertIn(r.status_code, (409, 422), r.content)
            self.assertEqual(r.json()["code"], code)
        roles = self.call("md1", "GET", "/api/v1/roles/").json()["data"]
        self.assertFalse(any(x["assignable_on_add_staff"] for x in roles))
        # Cover selects existing pool staff; no new account is created.
        before = User.objects.count()
        r = self.call("md1", "POST", "/api/v1/roles/cover/",
                      {"role": "sales_manager", "cover_staff_id": pool.pk})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(User.objects.count(), before)
        r = self.call("md1", "POST", "/api/v1/roles/cover/",
                      {"role": "gm", "username": "brandnew",
                       "full_name": "Brand New"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertFalse(User.objects.filter(username="brandnew").exists())

    def test_add_staff_vacant_role_derives_store(self):
        self.fin.delete() if False else None
        # Remove finished holder via direct fixture change: make vacant
        # by dismissing through role workflow is covered elsewhere;
        # here verify canonical role is accepted when vacant by using
        # a fresh role assignment state.
        from .models import RoleAssignment
        RoleAssignment.objects.filter(role="finished_store").delete()
        User.objects.filter(pk=self.fin.pk).update(
            role="unassigned", store_type=None, status="suspended")
        r = self.call("md1", "POST", "/api/v1/staff/",
                      {"username": "fin2", "full_name": "Fin Two",
                       "role": "finished_store",
                       "password": "TempPass123!"})
        self.assertEqual(r.status_code, 201, r.content)
        u = User.objects.get(username="fin2")
        self.assertEqual((u.role, u.store_type), ("store_officer", "finished"))
