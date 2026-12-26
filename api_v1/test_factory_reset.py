"""Factory reset (owner 2026-12-26): MD wipes the database completely
for fresh records; only the MD account survives. Confirm text RESET +
MD password re-entry; wrong confirm/password/non-MD deletes nothing."""
import json

from django.apps import apps
from django.test import TestCase

from accounts.models import User
from api_v1.models import ApiRecord, Notification
from audit.models import AuditLog
from bag_stock.models import BagPosition, MillingRecord
from pricing.models import PriceConfig
from .test_handover_workflow import PW, make_user


class FactoryResetTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.tokens = {n: self.login(n) for n in ("md1", "gm1", "raw1")}
        BagPosition.objects.create(material="maize", location="raw_store",
                                   bags=40)
        MillingRecord.objects.create(material="maize", bags=10,
                                     powder_kg=830, officer=self.raw,
                                     date="2026-12-26", shift="morning")
        PriceConfig.objects.create(channel="company", material_type="maize",
                                   product_size="10kg", price_per_unit=9000,
                                   effective_from="2026-12-01",
                                   created_by=self.md)
        ApiRecord.objects.create(kind="suppliers", payload={"name": "S1"})
        Notification.objects.create(user_id=self.gm.pk, title="Hi")
        AuditLog.objects.create(module="test", action="old_entry")

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def reset(self, who, body):
        return self.client.post(
            "/api/v1/factory-reset/", data=json.dumps(body),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def assert_nothing_deleted(self):
        self.assertEqual(User.objects.count(), 3)
        self.assertEqual(BagPosition.objects.count(), 1)
        self.assertEqual(MillingRecord.objects.count(), 1)
        self.assertEqual(PriceConfig.objects.count(), 1)

    def test_non_md_forbidden(self):
        r = self.reset("gm1", {"confirm": "RESET", "password": PW})
        self.assertEqual(r.status_code, 403, r.content)
        self.assert_nothing_deleted()

    def test_wrong_confirm_deletes_nothing(self):
        r = self.reset("md1", {"confirm": "reset", "password": PW})
        self.assertEqual(r.status_code, 422, r.content)
        self.assert_nothing_deleted()

    def test_wrong_password_deletes_nothing(self):
        r = self.reset("md1", {"confirm": "RESET", "password": "nope"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assert_nothing_deleted()

    def test_reset_keeps_only_md_login(self):
        r = self.reset("md1", {"confirm": "RESET", "password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "reset")
        # Only the MD account remains, credentials untouched.
        users = list(User.objects.all())
        self.assertEqual([u.username for u in users], ["md1"])
        self.assertEqual(users[0].role, "md")
        # Staff login is gone.
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": "gm1", "password": PW}),
            content_type="application/json")
        self.assertEqual(r.status_code, 401, r.content)
        # Everything else clean across every model (schema infra kept).
        keep = {("contenttypes", "contenttype"), ("auth", "permission"),
                ("accounts", "user"), ("audit", "auditlog")}
        for model in apps.get_models(include_auto_created=True):
            if (model._meta.app_label, model._meta.model_name) in keep:
                continue
            self.assertEqual(model._base_manager.count(), 0,
                             f"{model._meta.label} not wiped")
        # One fresh audit entry is the first record of the new database.
        logs = list(AuditLog.objects.all())
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].action, "factory_reset")
        self.assertEqual(logs[0].user_id, self.md.pk)
        self.login("md1")  # MD login still works with same password
