"""Audit partition fixes (2026-12-27): scoping, tiers, explicit choices,
viewer labels, receipt scope, dispute custody, signing off."""
import json
from datetime import datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from api_v1 import aggregates as AG
from api_v1.ageing import run_ageing_reminders
from api_v1.gaps import receipt_lookup
from api_v1.models import ApiRecord, Notification
from api_v1.notifications import notify_event
from api_v1.serializers import serialize

PW = "DemoPass123!"


def make_user(username, role, store_type=None):
    u = User(username=username, full_name=username.title(), role=role,
             store_type=store_type, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class AuditBase(TestCase):
    def setUp(self):
        self.md = make_user("a_md", "md")
        self.gm = make_user("a_gm", "manager")
        self.raw = make_user("a_raw", "store_officer", "raw")
        self.prod = make_user("a_prod", "production_officer")
        self.fin = make_user("a_fin", "store_officer", "finished")
        self.sm = make_user("a_sm", "sales_manager")
        self.tokens = {}
        for name in ("a_md", "a_gm", "a_raw", "a_prod", "a_fin", "a_sm"):
            r = self.client.post(
                "/api/v1/auth/login/",
                data=json.dumps({"username": name, "password": PW,
                                 "device_id": f"dev-{name}"}),
                content_type="application/json")
            self.assertEqual(r.status_code, 200, r.content)
            self.tokens[name] = r.json()["data"]["access"]

    def post(self, who, path, body=None):
        return self.client.post(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")


class ScopeTests(AuditBase):
    def test_stock_scoped_by_role_and_path(self):
        raw = AG.stock_balances("raw_store", self.raw)
        self.assertIn("raw_store", raw)
        self.assertNotIn("finished_store", raw)
        self.assertNotIn("sales_manager", raw)
        prod = AG.stock_balances("production", self.prod)
        self.assertIn("production", prod)
        self.assertNotIn("raw_store", prod)
        named = AG.stock_balances("gm", self.gm, "/api/v1/stock/finished/")
        self.assertIn("finished_store", named)
        self.assertNotIn("raw_store", named)
        self.assertEqual(AG.money_summary("raw_store", self.raw), {})

    def test_sm_outstanding_own_only_and_gm_report_no_cost(self):
        from commerce.models import ReportedSale
        for officer, buyer in ((self.sm, "Mine"), (self.gm, "Other")):
            ReportedSale.objects.create(
                date=timezone.localdate(), material="maize", packs=1,
                pack_size_kg=10, unit_price=Decimal("9000"),
                total=Decimal("9000"), buyer=buyer, recorded_by=officer)
        bal = AG.customer_balances("sales_manager", self.sm)
        names = {c["name"] for c in bal["customers"]}
        self.assertIn("Mine", names)
        self.assertNotIn("Other", names)
        gm_fig = AG.report_figures("/api/v1/reports/factory/", self.gm,
                                   "gm", {})
        self.assertNotIn("total_cost", json.dumps(gm_fig, default=str))


class ReceiptScopeTests(AuditBase):
    def test_non_party_and_production_bran_public_safe(self):
        from api_v1.models import BranCollection
        bran = BranCollection.objects.create(
            material="maize", customer_name="Secret Buyer", bags=3,
            recorded_by_id=self.raw.pk, status="pending_gm",
            amount_paid=Decimal("1000"))
        for user, role in ((self.prod, "production"),
                           (self.fin, "finished_store"), (None, None)):
            out = receipt_lookup(f"BRA-{bran.pk}",
                                 full=user is not None, user=user, role=role)
            self.assertEqual(
                set(out), {"reference", "status", "status_label",
                           "quantity", "date", "verified"}, role)
        full = receipt_lookup(f"BRA-{bran.pk}",
                              full=True, user=self.gm, role="gm")
        self.assertIn("customer_name", json.dumps(full, default=str))


class TierTests(AuditBase):
    def ids(self, rows):
        return sorted(r.user_id for r in rows)

    def test_cleaning_and_dispute_and_review_tiers(self):
        rows = notify_event("cleaning_count_difference", actor=self.raw,
                            sender=self.raw, extra_roles=("gm",),
                            reference="api:cleaning-jobs:1",
                            dedupe_suffix="warn")
        self.assertEqual(self.ids(rows), [self.gm.pk])
        rows = notify_event("cleaning_count_difference", actor=self.raw,
                            sender=self.raw, extra_roles=("md",),
                            reference="api:cleaning-jobs:2",
                            dedupe_suffix="final")
        self.assertEqual(self.ids(rows), [self.md.pk])
        rows = notify_event("handover_disputed", actor=self.fin,
                            sender=self.raw, receiver=self.fin,
                            extra_roles=("md",),
                            reference="api:finished-handovers:1",
                            dedupe_suffix="disputed")
        self.assertEqual(self.ids(rows), sorted([self.raw.pk, self.gm.pk]))
        rows = notify_event("needs_review", actor=self.prod,
                            sender=self.prod, extra_roles=("md",),
                            reference="api:milling-records:1",
                            dedupe_suffix="critical")
        self.assertEqual(self.ids(rows), [self.md.pk])

    def test_ageing_once_per_stage_sender_excluded_exact_payload(self):
        now = timezone.make_aware(datetime(2026, 12, 22, 9, 0))
        rec = ApiRecord.objects.create(
            kind="handovers", reference="AGE-X", status="pending",
            payload={"recipient_id": self.fin.pk},
            owner_id=self.raw.pk, owner_role="raw_store")
        ApiRecord.objects.filter(pk=rec.pk).update(
            created_at=now - timedelta(hours=50))
        run_ageing_reminders(now=now, include_daily=False,
                             include_backup=False)
        run_ageing_reminders(now=now + timedelta(days=1),
                             include_daily=False, include_backup=False)
        rows = Notification.objects.filter(
            reference=f"api:handovers:{rec.pk}")
        self.assertEqual(sorted(rows.values_list("user_id", flat=True)),
                         sorted([self.fin.pk, self.gm.pk]))
        self.assertEqual(rows.first().payload["resource"], "handovers")
        self.assertEqual(rows.first().payload["record_id"], rec.pk)


class ExplicitChoiceTests(AuditBase):
    def test_warehouse_picker_retired_and_delivery_explicit(self):
        r = self.post("a_fin", "/api/v1/warehouses/", {"name": "Depot"})
        self.assertEqual(r.status_code, 403, r.content)
        self.assertIsInstance(self.get("a_fin", "/api/v1/warehouses/")
                              .json()["data"], list)
        r = self.post("a_fin", "/api/v1/warehouse-deliveries/",
                      {"quantity": 5})
        self.assertEqual(r.status_code, 422, r.content)
        fields = r.json()["fields"]
        for key in ("material", "warehouse_id", "driver_name",
                    "driver_phone"):
            self.assertIn(key, fields)

    def test_direct_team_cleaning_bran_explicit(self):
        from pricing.models import PriceConfig
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit="7500", effective_from="2020-01-01",
            created_by=self.md)
        r = self.post("a_gm", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 1,
                       "buyer_name": "B"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("payment_status", r.json()["fields"])
        r = self.post("a_sm", "/api/v1/team-members/", {"name": "T One"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("channel", r.json()["fields"])

    def test_signing_off_plain(self):
        # Final cleanup: legacy signing endpoints are fenced 410 Gone
        # with the standard error shape; nothing requires signing.
        r = self.post("a_gm", "/api/v1/auth/signing/verify/", {})
        self.assertEqual(r.status_code, 410, r.content)
        body = r.json()
        self.assertEqual(body["code"], "signing_removed")
        self.assertIn("submit directly", body["message"])
        self.assertEqual(body["fields"], {})
        self.assertTrue(body["request_id"])


class SerializerTests(AuditBase):
    def test_machine_stripped_labels_unit_label_plain_note(self):
        rec = ApiRecord.objects.create(
            kind="milling-records", status="needs_review",
            payload={"machine": "Mill 1", "material": "maize",
                     "unit": "naira", "review_note": "[warning] Low yield",
                     "payment_status": "partial"},
            owner_id=self.prod.pk, owner_role="production")
        out = serialize(rec, "gm", user=self.gm)
        self.assertNotIn("machine", out)
        self.assertEqual(out["material_label"], "Maize")
        self.assertEqual(out["unit_label"], "₦")
        self.assertEqual(out["unit"], "naira")
        self.assertNotIn("[warning]", out["review_note"])
        self.assertIn("viewer_status", out)
        self.assertIn("status_label", out)

    def test_expense_viewer_status(self):
        # Complete on record: nobody waits, even for a row created
        # with the legacy pending status.
        from pricing.models import OperationalExpense
        exp = OperationalExpense.objects.create(
            date=timezone.localdate(), description="Fuel",
            amount=Decimal("5000"), recorded_by=self.md, status="pending")
        self.assertEqual(exp.status, "approved")
        out = serialize(exp, "md", user=self.md)
        self.assertEqual(out["viewer_status"], "complete")
        self.assertEqual(out["status_label"], "Complete")
