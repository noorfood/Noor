"""Stage 3: permissions, notifications once/relevant, FCM, audit."""
import json
from datetime import date
from unittest import mock

from django.test import TestCase, override_settings

from audit.models import AuditLog
from bag_stock.models import BagPosition, CleaningJob

from .models import Device, Notification
from .notifications import notify_event, register_device
from .sync_push_storage import FcmPushTransport, PushDeliveryError
from .test_handover_workflow import PW, make_user


class Stage3Tests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/",
                             data=json.dumps({"username": username,
                                              "password": PW}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        return data.get("access_token") or data.get("token") or data["access"]

    def call(self, user, method, path, body=None):
        fn = getattr(self.client, method.lower())
        if method == "GET":
            return fn(path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[user]}")
        return fn(path, data=json.dumps(body or {}),
                  content_type="application/json",
                  HTTP_AUTHORIZATION=f"Bearer {self.tokens[user]}")

    def test_only_md_creates_expense_gm_notified_history(self):
        # Sarah 2026-12-30 item 3.
        r = self.call("gm1", "POST", "/api/v1/expenses/",
                      {"amount": 1000, "description": "Fuel",
                       "category": "transport"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.call("md1", "POST", "/api/v1/expenses/",
                      {"amount": 1000, "description": "Fuel",
                       "category": "transport"})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertEqual(r.json()["data"]["status"], "approved")
        rows = Notification.objects.filter(kind="expense_recorded")
        # 2026-12-30d: GM is not notified about expenses at all.
        self.assertNotIn(self.gm.pk, [x.user_id for x in rows])
        self.assertFalse(Notification.objects.filter(
            kind="expense_approval_needed").exists())
        # 2026-12-30d: GM expenses forbidden completely.
        r = self.call("gm1", "GET", "/api/v1/expenses/")
        self.assertEqual(r.status_code, 403, r.content)

    def test_full_factory_report_md_gm_only(self):
        for path in ("/api/v1/reports/?period=daily",
                     "/api/v1/reports/weekly/",
                     "/api/v1/reports/monthly-snapshot/",
                     "/api/v1/reports/daily-records/",
                     "/api/v1/reports/company-flow/",
                     "/api/v1/reports/production/",
                     "/api/v1/reports/sales/"):
            for user in ("md1", "gm1"):
                r = self.call(user, "GET", path)
                self.assertEqual(r.status_code, 200, (user, path, r.content))
            for user in ("raw1", "prod1", "fin1", "sm1"):
                r = self.call(user, "GET", path)
                self.assertEqual(r.status_code, 403, (user, path, r.content))

    def test_bran_generic_suppressed_specific_events(self):
        self.assertEqual(notify_event(
            "bran_event", actor=self.raw, sender=self.raw,
            receiver=self.gm, reference="api:bran_collection:1",
            dedupe_suffix="recorded"), [])
        rows = notify_event(
            "bran_confirm_needed", actor=self.raw, sender=self.raw,
            reference="api:bran_collection:1", dedupe_suffix="pending_gm")
        self.assertEqual([r.user_id for r in rows], [self.gm.pk])
        self.assertNotIn("Bran event", rows[0].title)
        rows = notify_event(
            "bran_decided", actor=self.gm, sender=self.raw,
            receiver=self.raw, reference="api:bran_collection:1",
            dedupe_suffix="confirmed")
        self.assertEqual([r.user_id for r in rows], [self.raw.pk])

    def test_return_notifies_sender_only_dispute_md_gm(self):
        rows = notify_event(
            "handover_returned", actor=self.fin, sender=self.prod,
            receiver=self.fin, extra_roles=("gm", "md"),
            reference="api:finished-handovers:5", dedupe_suffix="returned")
        self.assertEqual([r.user_id for r in rows], [self.prod.pk])
        rows = notify_event(
            "money_returned", actor=self.gm, sender=self.sm,
            receiver=self.gm, extra_roles=("md",),
            reference="api:money-handovers:5", dedupe_suffix="returned")
        self.assertEqual([r.user_id for r in rows], [self.sm.pk])

    def test_cleaning_difference_one_notification_each(self):
        for loc in ("raw_store", "clean_store", "cleaning"):
            BagPosition.objects.update_or_create(
                material="maize", location=loc, defaults={"bags": 100})
        job = CleaningJob.objects.create(
            date=date.today(), material="maize", cleaner="C", issued_bags=10,
            issued_by=self.raw, status="in_progress")
        r = self.call("raw1", "POST",
                      f"/api/v1/cleaning-jobs/{job.pk}/returns/",
                      {"clean_bags": 8, "is_final": True,
                       "shortage_confirmed": True,
                       "shortage_reason": "2 bags missing"})
        self.assertIn(r.status_code, (200, 201), r.content)
        rows = Notification.objects.filter(
            kind="cleaning_count_difference")
        # Final shortfall is critical: MD only, never both.
        self.assertEqual(sorted(x.user_id for x in rows), [self.md.pk])
        self.assertEqual(Notification.objects.filter(
            kind="needs_review",
            reference__contains="cleaning").count(), 0)

    def test_audit_records_mutations_and_refused_sensitive(self):
        before = AuditLog.objects.count()
        self.call("gm1", "POST", "/api/v1/expenses/", {"amount": 5})
        self.call("md1", "POST", "/api/v1/expenses/",
                  {"amount": 1000, "description": "Fuel",
                   "category": "transport"})
        self.call("raw1", "POST", "/api/v1/suppliers/",
                  {"name": "Audit Supplier"})
        rows = AuditLog.objects.order_by("id")[before:]
        actions = {(r.module, r.action) for r in rows}
        self.assertIn(("expenses", "create_refused"), actions)
        self.assertIn(("expenses", "create"), actions)
        self.assertTrue(any(m == "suppliers" for m, _a in actions), actions)
        # No secrets/bodies stored.
        for r in rows:
            self.assertNotIn(PW, r.description + r.new_data)

    def test_fcm_payload_high_priority_channel_generic(self):
        transport = FcmPushTransport.__new__(FcmPushTransport)
        transport.project_id = "noor-test"
        req = transport._build_request(
            "token-1", "Handover waiting",
            "A handover is waiting for your confirmation.",
            {"notification_id": "7", "resource": "finished-handovers",
             "record_id": "3"}, bearer="x")
        payload = json.loads(req.data)
        msg = payload["message"]
        self.assertEqual(msg["android"]["priority"], "HIGH")
        self.assertEqual(msg["android"]["notification"]["channel_id"],
                         "noor")
        self.assertEqual(
            msg["android"]["notification"]["notification_priority"],
            "PRIORITY_HIGH")
        self.assertEqual(msg["data"]["record_id"], "3")

    def test_dead_push_token_deactivates_device(self):
        register_device(self.sm, "phone-1", push_token="dead-token",
                        platform="android")

        class Dead:
            def send(self, token, title, body, data=None):
                err = PushDeliveryError("gone")
                err.dead_token = True
                raise err

        with override_settings(NOOR_PUSH_TRANSPORT=Dead()):
            rows = notify_event(
                "handover_waiting", actor=self.fin, sender=self.fin,
                receiver=self.sm, reference="api:sales-handovers:99",
                dedupe_suffix="waiting")
        self.assertEqual(rows[0].push_status, "failed")
        dev = Device.objects.get(user_id=self.sm.pk, device_id="phone-1")
        self.assertFalse(dev.is_active)
        self.assertEqual(dev.push_token, "")
