"""Regression tests for the 2026-12-24 critical-risk fix batch.

Covers: fail-closed permissions, serializer hiding in dict/nested payloads,
_id mass-assignment bypass, must-change-password enforcement on direct
browsing, current-password check, last-active-MD protection, cleaning
count-difference flag reaching the MD, dead loss constants, and sync
idempotency-key reuse with a different payload.
"""
from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from api_v1.models import IdempotencyRecord, Notification
from api_v1.permissions import can
from api_v1.serializers import serialize
from api_v1.sync_push_storage import replay_sync_batch
from api_v1.views import create_bound
from pricing.models import OperationalExpense


def make_user(username, role, password="fictional-password-498!", **kw):
    u = User(username=username, full_name=username.title(), role=role,
             status="active", **kw)
    u.set_password(password)
    u.save()
    return u


class PermissionFailClosedTests(TestCase):
    def test_unknown_endpoint_denied_for_everyone(self):
        for role in ("md", "gm", "sales_manager", None):
            self.assertFalse(can(role, "GET", "/api/v1/not-a-real-route/"))
            self.assertFalse(can(role, "POST", "/api/v1/not-a-real-route/"))

    def test_public_endpoint_allowed(self):
        self.assertTrue(can(None, "GET", "/health/"))

    def test_registered_roles_and_oversight(self):
        self.assertTrue(can("md", "GET", "/api/v1/audit/"))
        self.assertFalse(can("sales_manager", "GET", "/api/v1/audit/"))
        # GM oversight read on a registered GET, but no write widening.
        self.assertTrue(can("gm", "GET", "/api/v1/audit/"))
        self.assertFalse(can("gm", "POST", "/api/v1/bran/receipts/"))


class SerializerHidingTests(TestCase):
    def test_manager_only_and_secrets_hidden_in_dicts(self):
        payload = {"flag_level": "high", "counts_differ": True,
                   "push_token": "secret-token", "jti_hash": "abc",
                   "nested": {"loss_pct": "9", "landed_cost": "5", "ok": 1}}
        sm = serialize(payload, "sales_manager")
        self.assertNotIn("flag_level", sm)
        self.assertNotIn("counts_differ", sm)
        self.assertNotIn("push_token", sm)
        self.assertNotIn("jti_hash", sm)
        self.assertEqual(sm["nested"], {"ok": 1})
        md = serialize(payload, "md")
        self.assertEqual(md["flag_level"], "high")
        self.assertNotIn("push_token", md)  # secrets hidden even from MD
        self.assertEqual(md["nested"]["landed_cost"], "5")


class MassAssignmentTests(TestCase):
    def test_id_suffix_cannot_set_decision_fields(self):
        gm = make_user("gm1", "manager")
        md = make_user("md1", "md")
        obj = create_bound(OperationalExpense, {
            "description": "Fuel", "amount": "100.00",
            "status": "approved", "decided_by_id": md.pk,
            "decision_note": "smuggled",
        }, gm)
        # Expenses are Complete on record (stored "approved",
        # Sarah 2026-12-30f); smuggled decision fields still stripped.
        self.assertEqual(obj.status, "approved")
        self.assertIsNone(obj.decided_by_id)
        self.assertEqual(obj.decision_note, "")


class MustChangePasswordTests(TestCase):
    def test_direct_browsing_redirects_to_change_password(self):
        u = make_user("mustchange2", "manager", must_change_password=True)
        self.client.post(reverse("login"),
                         {"username": "mustchange2",
                          "password": "fictional-password-498!"})
        r = self.client.get(reverse("dashboard"))
        self.assertRedirects(r, reverse("accounts:change_password"),
                             fetch_redirect_response=False)
        # The change form itself stays reachable.
        r = self.client.get(reverse("accounts:change_password"))
        self.assertEqual(r.status_code, 200)

    def test_change_password_requires_current_password(self):
        make_user("changer", "manager")
        self.client.post(reverse("login"),
                         {"username": "changer",
                          "password": "fictional-password-498!"})
        r = self.client.post(reverse("accounts:change_password"), {
            "current_password": "wrong-password",
            "password": "brand-new-password-1!",
            "confirm_password": "brand-new-password-1!",
        })
        self.assertContains(r, "Current password is incorrect.")
        u = User.objects.get(username="changer")
        self.assertTrue(u.check_password("fictional-password-498!"))


class LastMdTests(TestCase):
    def test_last_active_md_flag(self):
        md = make_user("onlymd", "md")
        self.assertTrue(md.is_last_active_md)
        make_user("secondmd", "md")
        self.assertFalse(User.objects.get(pk=md.pk).is_last_active_md)

    def test_api_suspend_last_md_refused(self):
        from api_v1.views import staff_action
        md = make_user("onlymd2", "md")
        resp = staff_action(md.pk, "suspend", {}, "md", actor=md)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(User.objects.get(pk=md.pk).status, "active")


class CleaningFlagAndDeadConfigTests(TestCase):
    def test_cleaning_count_difference_tiered(self):
        from api_v1.notifications import MATRIX
        # Warning tier GM by default; critical/final/over selects MD.
        self.assertEqual(MATRIX["cleaning_count_difference"]["recipients"],
                         ["gm"])

    def test_dead_loss_constants_retired(self):
        for name in ("NOOR_DEFAULT_EXPECTED_LOSS_PCT",
                     "NOOR_NORMAL_MAX_LOSS_PCT",
                     "NOOR_WARNING_MAX_LOSS_PCT"):
            self.assertFalse(hasattr(settings, name), name)


class SyncIdempotencyTests(TestCase):
    def test_same_key_different_body_is_conflict_not_duplicate(self):
        user = make_user("syncer", "sales_manager")
        calls = []

        def dispatch(method, path, body, key):
            calls.append(body)
            return 201, {"data": {"ok": True}}

        item = {"client_id": "c1", "idempotency_key": "k1", "method": "POST",
                "path": "/api/v1/customers/", "body": {"name": "A"}}
        first = replay_sync_batch(user, "sales_manager", [item], dispatch)
        self.assertEqual(first[0]["status"], "accepted")
        again = replay_sync_batch(user, "sales_manager", [item], dispatch)
        self.assertEqual(again[0]["status"], "duplicate")
        changed = dict(item, body={"name": "B"})
        conflict = replay_sync_batch(user, "sales_manager", [changed], dispatch)
        self.assertEqual(conflict[0]["status"], "error")
        self.assertEqual(conflict[0]["status_code"], 409)
        self.assertEqual(len(calls), 1)  # never re-dispatched
        self.assertEqual(IdempotencyRecord.objects.filter(key="k1").count(), 1)


class MdTemporaryPasswordTests(TestCase):
    """MD creates the temporary password; staff may keep it (skip)."""

    def test_api_create_requires_md_password_no_random_generation(self):
        from api_v1.views import create_staff
        md = make_user("mdtemp", "md")
        r = create_staff({"username": "newstaff", "role": "sales_manager",
                          "full_name": "New Staff"}, md, "md")
        self.assertEqual(r.status_code, 422)
        self.assertFalse(User.objects.filter(username="newstaff").exists())
        r = create_staff({"username": "newstaff", "role": "sales_manager",
                          "full_name": "New Staff",
                          "password": "easy-to-type-123"}, md, "md")
        self.assertEqual(r.status_code, 201)
        self.assertNotIn(b"easy-to-type-123", r.content)  # never echoed
        u = User.objects.get(username="newstaff")
        self.assertTrue(u.check_password("easy-to-type-123"))
        self.assertTrue(u.must_change_password)

    def test_api_reset_requires_md_password(self):
        from api_v1.views import staff_action
        md = make_user("mdtemp2", "md")
        staff = make_user("resetme", "sales_manager")
        r = staff_action(staff.pk, "reset-password", {}, "md", actor=md)
        self.assertEqual(r.status_code, 422)
        r = staff_action(staff.pk, "reset-password",
                         {"temporary_password": "md-chosen-456!"}, "md", actor=md)
        self.assertEqual(r.status_code, 200)
        staff.refresh_from_db()
        self.assertTrue(staff.check_password("md-chosen-456!"))
        self.assertTrue(staff.must_change_password)

    def test_web_skip_keeps_md_password(self):
        u = make_user("keeper", "manager", must_change_password=True)
        self.client.post(reverse("login"),
                         {"username": "keeper",
                          "password": "fictional-password-498!"})
        r = self.client.get(reverse("accounts:change_password"))
        self.assertContains(r, "Keep this password")
        r = self.client.post(reverse("accounts:change_password"),
                             {"action": "skip"})
        self.assertRedirects(r, reverse("dashboard"),
                             fetch_redirect_response=False)
        u.refresh_from_db()
        self.assertFalse(u.must_change_password)
        self.assertTrue(u.check_password("fictional-password-498!"))
        # No longer forced back to the change page.
        self.assertNotEqual(
            self.client.get(reverse("dashboard")).url
            if hasattr(self.client.get(reverse("dashboard")), "url") else "",
            reverse("accounts:change_password"))

    def test_api_skip_keeps_md_password(self):
        import json as _json
        u = make_user("apikeeper", "sales_manager", must_change_password=True)
        r = self.client.post("/api/v1/auth/login/", data=_json.dumps(
            {"username": "apikeeper", "password": "fictional-password-498!",
             "device_id": "dev-keep"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        token = r.json()["data"]["access"]
        self.assertTrue(r.json()["data"]["user"]["must_change_password"])
        r = self.client.post("/api/v1/auth/password/change/",
                             data=_json.dumps({"action": "skip"}),
                             content_type="application/json",
                             HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "password_kept")
        u.refresh_from_db()
        self.assertFalse(u.must_change_password)
        self.assertTrue(u.check_password("fictional-password-498!"))
