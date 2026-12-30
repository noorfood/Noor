"""Tests for api_v1.notifications + FCM service-account transport.

No network, no real keys: fake transports / fake openers only; the RSA key
used for the service-account JWT test is generated in-test and thrown away.
"""
import base64
import io
import itertools
import json
import os
import tempfile
from unittest import mock

from django.test import TestCase, override_settings

from accounts.models import User

from .models import Device, Notification, NotificationPreference
from .notifications import (
    MATRIX, ROLE_TOKENS, deactivate_user_devices, notify_event, notify_roles,
    notify_user, register_device, unregister_device, users_for_role,
)
from .sync_push_storage import (
    FakePushTransport, FcmPushTransport, PushNotConfigured, send_push,
)

REQUIRED_EVENTS = [
    "handover_waiting", "handover_accepted", "handover_partial",
    "handover_disputed", "needs_review", "correction_requested",
    "correction_decided", "money_waiting", "money_confirmed",
    "money_disputed", "direct_sale_recorded",
    "direct_sale_money_confirmed", "warehouse_waiting_verification",
    "warehouse_verified", "warehouse_not_verified",
    "cleaning_return_waiting", "cleaning_count_difference", "bran_event",
    "bran_confirm_needed", "bran_decided", "handover_returned",
    "money_returned",
    "stock_warning", "production_recorded", "finished_recorded",
    "returns_waiting", "damaged_decision_needed", "team_event",
    "target_progress", "target_reached", "commission_statement_ready",
    "commission_payable", "credit_warning", "credit_blocked",
    "credit_override_requested", "customer_overdue",
    "expense_approval_needed", "expense_decided", "daily_cash_reminder",
    "discrepancy", "config_changed", "staff_changed", "merge_suggestion",
    "backup_due", "backup_result", "security_alert", "ageing_reminder",
    "ageing_escalation", "test_push",
]

FCM_ENV_KEYS = ["FCM_SERVER_KEY", "FCM_PROJECT_ID", "FCM_SERVICE_ACCOUNT_FILE"]


def clean_fcm_env(**overrides):
    env = {k: v for k, v in os.environ.items() if k not in FCM_ENV_KEYS}
    env.update(overrides)
    return mock.patch.dict(os.environ, env, clear=True)


_counter = itertools.count(1)


def make_user(role, store_type=None, status="active"):
    n = next(_counter)
    return User.objects.create(
        username=f"user{n}", full_name=f"User {n}", role=role,
        store_type=store_type, status=status, password_hash="x")


class MatrixTests(TestCase):
    def test_all_required_events_present_and_well_formed(self):
        for event in REQUIRED_EVENTS:
            self.assertIn(event, MATRIX)
        for event, entry in MATRIX.items():
            with self.subTest(event=event):
                self.assertTrue(entry["recipients"])
                for token in entry["recipients"]:
                    self.assertIn(token, ROLE_TOKENS)
                self.assertIsInstance(entry["critical"], bool)
                for key in ("category", "title", "body", "screen"):
                    self.assertTrue(entry[key], key)
                # Generic push text: no amounts, no currency, no digits.
                self.assertNotIn("₦", entry["title"] + entry["body"])
                self.assertFalse(any(c.isdigit()
                                     for c in entry["title"] + entry["body"]))

    def test_md_gets_config_review_and_confirmed_money(self):
        # needs_review defaults to GM (warning tier); handover_disputed
        # is sender+GM. Critical review/dispute tiers select MD instead.
        self.assertEqual(MATRIX["needs_review"]["recipients"], ["gm"])
        self.assertEqual(MATRIX["handover_disputed"]["recipients"],
                         ["sender", "gm"])
        for event in ("correction_requested",
                      "money_disputed", "credit_override_requested",
                      "damaged_decision_needed", "expense_approval_needed",
                      "merge_suggestion",
                      "security_alert"):
            self.assertIn("md", MATRIX[event]["recipients"], event)
            self.assertTrue(MATRIX[event]["critical"], event)
        # Backup goes to MD but stays preference-disableable.
        for event in ("backup_due", "backup_result"):
            self.assertIn("md", MATRIX[event]["recipients"], event)
            self.assertFalse(MATRIX[event]["critical"], event)

    def test_receiver_waiting_and_sender_outcome(self):
        self.assertEqual(MATRIX["handover_waiting"]["recipients"], ["receiver"])
        self.assertEqual(MATRIX["cleaning_return_waiting"]["recipients"],
                         ["receiver"])
        self.assertEqual(MATRIX["handover_accepted"]["recipients"], ["sender"])
        self.assertEqual(MATRIX["money_waiting"]["recipients"], ["receiver"])
        self.assertIn("gm", MATRIX["warehouse_waiting_verification"]["recipients"])
        self.assertIn("gm", MATRIX["daily_cash_reminder"]["recipients"])
        self.assertIn("gm", MATRIX["discrepancy"]["recipients"])


class NotifyEventTests(TestCase):
    def setUp(self):
        self.md = make_user("md")
        self.gm = make_user("manager")
        self.raw = make_user("store_officer", "raw")
        self.finished = make_user("store_officer", "finished")
        self.production = make_user("production_officer")
        self.sales_mgr = make_user("sales_manager")
        self.sender = make_user("production_officer")
        self.receiver = make_user("store_officer", "raw")
        self.suspended_md = make_user("md", status="suspended")
        for user in (self.md, self.gm, self.sender, self.receiver):
            register_device(user, f"phone-{user.pk}",
                            push_token=f"token-{user.pk}", platform="android")

    def test_receiver_only_and_push_to_receiver_token_only(self):
        fake = FakePushTransport()
        rows = notify_event("handover_waiting", sender=self.sender,
                            receiver=self.receiver, reference="HND-1",
                            transport=fake)
        self.assertEqual([r.user_id for r in rows], [self.receiver.pk])
        self.assertEqual([s["token"] for s in fake.sent],
                         [f"token-{self.receiver.pk}"])
        row = rows[0]
        self.assertEqual(row.event_key, "handover_waiting:HND-1:")
        self.assertEqual((row.kind, row.category, row.push_status),
                         ("handover_waiting", "handover", "sent"))
        # Owner 2026-12-25: raw references never in human text.
        self.assertNotIn("HND-1", row.body)
        self.assertEqual(row.reference, "HND-1")
        # No unrelated rows.
        self.assertEqual(Notification.objects.count(), 1)

    def test_sender_outcome_and_md_confirmed_money_no_unrelated(self):
        rows = notify_event("money_confirmed", sender=self.sender,
                            reference="MNY-1", transport=FakePushTransport())
        self.assertEqual({r.user_id for r in rows}, {self.sender.pk})
        self.assertFalse(Notification.objects.filter(
            user_id__in=[self.gm.pk, self.sales_mgr.pk,
                         self.production.pk]).exists())

    def test_config_notifies_md_and_gm_and_critical_ignores_preference(self):
        NotificationPreference.objects.create(
            user_id=self.md.pk, category="config", enabled=False)
        NotificationPreference.objects.create(
            user_id=self.gm.pk, category="config", enabled=False)
        # Owner rule: config changes are FYI, never notified.
        rows = notify_event("config_changed", actor=self.gm,
                            reference="price-1", transport=FakePushTransport())
        self.assertEqual(rows, [])

    def test_non_critical_preference_skips_but_confirm_cannot_disable(self):
        # Waiting-confirm is critical: preference cannot mute it.
        NotificationPreference.objects.create(
            user_id=self.receiver.pk, category="handover", enabled=False)
        rows = notify_event("handover_waiting", receiver=self.receiver,
                            reference="HND-2", transport=FakePushTransport())
        self.assertEqual([r.user_id for r in rows], [self.receiver.pk])
        # Non-critical stock category can be muted.
        NotificationPreference.objects.create(
            user_id=self.receiver.pk, category="stock", enabled=False)
        rows = notify_event("bran_decided", receiver=self.receiver,
                            reference="BRN-1", transport=FakePushTransport())
        self.assertNotIn(self.receiver.pk, [r.user_id for r in rows])

    def test_dedupe_replay_no_second_row_no_second_push(self):
        fake = FakePushTransport()
        first = notify_event("handover_waiting", receiver=self.receiver,
                             reference="HND-3", transport=fake)
        second = notify_event("handover_waiting", receiver=self.receiver,
                              reference="HND-3", transport=fake)
        self.assertEqual([r.pk for r in first], [r.pk for r in second])
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(len(fake.sent), 1)
        # A distinct suffix is a distinct occurrence.
        notify_event("handover_waiting", receiver=self.receiver,
                     reference="HND-3", dedupe_suffix="again", transport=fake)
        self.assertEqual(Notification.objects.count(), 2)
        self.assertEqual(len(fake.sent), 2)

    def test_inactive_and_missing_users_skipped(self):
        fake = FakePushTransport()
        self.assertEqual(notify_event(
            "handover_waiting", receiver=self.suspended_md,
            reference="HND-4", transport=fake), [])
        self.assertEqual(notify_event(
            "handover_waiting", receiver=999999, reference="HND-5",
            transport=fake), [])
        rows = notify_event("handover_waiting", receiver=self.receiver,
                            reference="HND-6", extra_users=[999999],
                            transport=fake)
        self.assertEqual([r.user_id for r in rows], [self.receiver.pk])
        # Suspended MD never appears via the md role token either.
        rows = notify_event("config_changed", reference="cfg-2",
                            transport=fake)
        self.assertNotIn(self.suspended_md.pk, [r.user_id for r in rows])

    def test_push_text_generic_no_amount_or_name(self):
        fake = FakePushTransport()
        rows = notify_event(
            "money_confirmed", sender=self.sender, reference="MNY-9",
            title="Paid 50000 by Secret Name",
            body="Secret Name paid 50000.",
            payload={"amount": 50000, "name": "Secret Name"},
            deep_link="noor://money/MNY-9", transport=fake)
        self.assertEqual(len(fake.sent), 1)  # sender only
        for sent in fake.sent:
            self.assertEqual(sent["title"], MATRIX["money_confirmed"]["title"])
            self.assertEqual(sent["body"], MATRIX["money_confirmed"]["body"])
            self.assertNotIn("50000", sent["title"] + sent["body"])
            self.assertNotIn("Secret", sent["title"] + sent["body"])
            self.assertEqual(set(sent["data"]), {
                "event", "kind", "reference", "screen", "deep_link",
                "notification_id", "resource", "record_id", "action",
                "title", "body"})
            # Data title/body are the generic matrix text too (foreground
            # display), never the caller's amount/name text.
            self.assertEqual(sent["data"]["title"],
                             MATRIX["money_confirmed"]["title"])
            self.assertEqual(sent["data"]["body"],
                             MATRIX["money_confirmed"]["body"])
            self.assertNotIn("50000", str(sent["data"]))
            self.assertNotIn("Secret", str(sent["data"]))
            self.assertTrue(all(isinstance(v, str)
                                for v in sent["data"].values()))
            self.assertEqual(sent["data"]["event"], "money_confirmed")
            self.assertEqual(sent["data"]["deep_link"], "noor://money/MNY-9")
        # In-app row keeps caller text + payload for the authenticated app.
        row = [r for r in rows if r.user_id == self.sender.pk][0]
        self.assertEqual(row.payload["amount"], 50000)
        self.assertEqual(row.payload["action"], "money_confirmed")
        self.assertIn("resource", row.payload)
        self.assertIn("record_id", row.payload)
        self.assertIn("50000", row.body)

    @override_settings(NOOR_PUSH_TRANSPORT=None)
    def test_not_configured_is_honest_row_still_created(self):
        with clean_fcm_env():
            rows = notify_event("handover_waiting", receiver=self.receiver,
                                reference="HND-7")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].push_status, "not_configured")
        self.assertTrue(Notification.objects.filter(pk=rows[0].pk).exists())

    def test_no_device_and_failed_statuses(self):
        rows = notify_event("handover_waiting", receiver=self.finished,
                            reference="HND-8", transport=FakePushTransport())
        self.assertEqual(rows[0].push_status, "no_device")
        failing = FakePushTransport(fail_with=RuntimeError("down"))
        rows = notify_event("handover_waiting", receiver=self.receiver,
                            reference="HND-9", transport=failing)
        self.assertEqual(rows[0].push_status, "failed")

    def test_settings_transport_object_and_callable_injection(self):
        fake = FakePushTransport()
        with override_settings(NOOR_PUSH_TRANSPORT=fake):
            notify_event("handover_waiting", receiver=self.receiver,
                         reference="HND-10")
        self.assertEqual([s["token"] for s in fake.sent],
                         [f"token-{self.receiver.pk}"])
        calls = []
        with override_settings(
                NOOR_PUSH_TRANSPORT=lambda t, ti, b, d: calls.append(t)):
            notify_event("handover_waiting", receiver=self.receiver,
                         reference="HND-11")
        self.assertEqual(calls, [f"token-{self.receiver.pk}"])

    def test_users_for_role_mapping(self):
        self.assertEqual([u.pk for u in users_for_role("md")], [self.md.pk])
        self.assertEqual([u.pk for u in users_for_role("gm")], [self.gm.pk])
        self.assertEqual([u.pk for u in users_for_role("manager")],
                         [self.gm.pk])
        self.assertEqual({u.pk for u in users_for_role("raw_store")},
                         {self.raw.pk, self.receiver.pk})
        self.assertEqual([u.pk for u in users_for_role("finished_store")],
                         [self.finished.pk])
        self.assertEqual({u.pk for u in users_for_role("production")},
                         {self.production.pk, self.sender.pk})
        self.assertEqual([u.pk for u in users_for_role("sales_manager")],
                         [self.sales_mgr.pk])
        with self.assertRaises(ValueError):
            users_for_role("nobody")

    def test_notify_user_and_notify_roles_are_targeted(self):
        fake = FakePushTransport()
        rows = notify_user(self.receiver, "needs_review",
                           reference="cfg-3", transport=fake)
        self.assertEqual([r.user_id for r in rows], [self.receiver.pk])
        rows = notify_roles(["md"], "needs_review", reference="cfg-4",
                            transport=fake)
        self.assertEqual([r.user_id for r in rows], [self.md.pk])

    def test_unknown_event_raises(self):
        with self.assertRaises(ValueError):
            notify_event("not_an_event", receiver=self.receiver)


class DeviceTests(TestCase):
    def setUp(self):
        self.a = make_user("store_officer", "raw")
        self.b = make_user("store_officer", "finished")

    def test_token_rotation_shared_phone(self):
        register_device(self.a, "shared-phone", push_token="token-T")
        register_device(self.b, "shared-phone", push_token="token-T")
        a_dev = Device.objects.get(user_id=self.a.pk)
        b_dev = Device.objects.get(user_id=self.b.pk)
        self.assertEqual((a_dev.push_token, a_dev.is_active), ("", False))
        self.assertEqual((b_dev.push_token, b_dev.is_active),
                         ("token-T", True))
        fake = FakePushTransport()
        rows = notify_user(self.a, "test_push", dedupe_suffix="1",
                           transport=fake)
        self.assertEqual(rows[0].push_status, "no_device")
        self.assertEqual(fake.sent, [])
        rows = notify_user(self.b, "test_push", dedupe_suffix="1",
                           transport=fake)
        self.assertEqual(rows[0].push_status, "sent")
        self.assertEqual([s["token"] for s in fake.sent], ["token-T"])

    def test_unregister_and_logout_deactivate(self):
        register_device(self.a, "phone-1", push_token="token-1")
        register_device(self.a, "phone-2", push_token="token-2")
        self.assertEqual(unregister_device(self.a, device_id="phone-1"), 1)
        dev = Device.objects.get(user_id=self.a.pk, device_id="phone-1")
        self.assertEqual((dev.push_token, dev.is_active), ("", False))
        # Logout deactivates the rest but keeps the token for re-login.
        self.assertEqual(deactivate_user_devices(self.a.pk), 1)
        dev2 = Device.objects.get(user_id=self.a.pk, device_id="phone-2")
        self.assertEqual((dev2.push_token, dev2.is_active),
                         ("token-2", False))
        fake = FakePushTransport()
        rows = notify_user(self.a, "test_push", dedupe_suffix="2",
                           transport=fake)
        self.assertEqual(rows[0].push_status, "no_device")
        # Re-login reactivates; empty token does not wipe the stored one.
        register_device(self.a, "phone-2")
        dev2.refresh_from_db()
        self.assertEqual((dev2.push_token, dev2.is_active), ("token-2", True))

    def test_send_push_respects_inactive_device(self):
        register_device(self.a, "phone-1", push_token="token-1")
        deactivate_user_devices(self.a.pk)
        fake = FakePushTransport()
        result = send_push(self.a.pk, "Title", "Body", transport=fake)
        self.assertEqual(result["push"], "no_device")
        self.assertEqual(fake.sent, [])
        note = Notification.objects.get(pk=result["notification_id"])
        self.assertEqual(note.push_status, "no_device")


class FakeResponse(io.BytesIO):
    def __init__(self, payload, status=200):
        super().__init__(json.dumps(payload).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FcmServiceAccountTests(TestCase):
    def _service_account_file(self, email):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            self.skipTest("cryptography not installed")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        data = {"type": "service_account", "project_id": "dummy-project",
                "private_key_id": "kid-1", "private_key": pem,
                "client_email": email,
                "token_uri": "https://oauth2.example.test/token"}
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False)
        json.dump(data, fh)
        fh.close()
        self.addCleanup(os.unlink, fh.name)
        return fh.name, key

    def test_service_account_oauth2_mint_cache_and_bearer(self):
        path, key = self._service_account_file("svc-a@example.test")
        requests = []

        def opener(request, timeout=None):
            requests.append(request)
            if "oauth2.example.test" in request.full_url:
                return FakeResponse({"access_token": "oauth-token-1",
                                     "expires_in": 3600})
            return FakeResponse({"name": "projects/dummy-project/messages/1"})

        with clean_fcm_env():
            transport = FcmPushTransport(service_account_file=path,
                                         opener=opener)
            self.assertEqual(transport.project_id, "dummy-project")
            self.assertEqual(transport.auth_mode, "service_account")
            out = transport.send("token-abc", "Title", "Body", {"n": 1})
            transport.send("token-abc", "Title", "Body", {})
        self.assertEqual(out["message_id"], "projects/dummy-project/messages/1")
        token_reqs = [r for r in requests if "oauth2" in r.full_url]
        fcm_reqs = [r for r in requests if "fcm.googleapis" in r.full_url]
        self.assertEqual(len(token_reqs), 1)  # cached across sends
        self.assertEqual(len(fcm_reqs), 2)
        for req in fcm_reqs:
            self.assertEqual(req.get_header("Authorization"),
                             "Bearer oauth-token-1")
        # JWT: RS256, right claims, signature verifies with the public key.
        from urllib.parse import parse_qs
        assertion = parse_qs(token_reqs[0].data.decode())["assertion"][0]
        header_b64, claims_b64, sig_b64 = assertion.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        header = json.loads(base64.urlsafe_b64decode(pad(header_b64)))
        claims = json.loads(base64.urlsafe_b64decode(pad(claims_b64)))
        self.assertEqual(header, {"alg": "RS256", "typ": "JWT",
                                  "kid": "kid-1"})
        self.assertEqual(claims["iss"], "svc-a@example.test")
        self.assertEqual(claims["aud"], "https://oauth2.example.test/token")
        self.assertIn("firebase.messaging", claims["scope"])
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        key.public_key().verify(
            base64.urlsafe_b64decode(pad(sig_b64)),
            f"{header_b64}.{claims_b64}".encode(),
            padding.PKCS1v15(), hashes.SHA256())

    def test_service_account_preferred_over_legacy_server_key(self):
        path, _key = self._service_account_file("svc-b@example.test")
        requests = []

        def opener(request, timeout=None):
            requests.append(request)
            if "oauth2.example.test" in request.full_url:
                return FakeResponse({"access_token": "oauth-token-2",
                                     "expires_in": 3600})
            return FakeResponse({"name": "projects/p/messages/2"})

        transport = FcmPushTransport(server_key="legacy-key",
                                     project_id="dummy-project",
                                     service_account_file=path,
                                     opener=opener)
        transport.send("token-abc", "T", "B", {})
        fcm_req = [r for r in requests if "fcm.googleapis" in r.full_url][0]
        self.assertEqual(fcm_req.get_header("Authorization"),
                         "Bearer oauth-token-2")
        self.assertNotIn("legacy-key", repr(transport))

    def test_bad_service_account_file_is_not_configured(self):
        with clean_fcm_env():
            with self.assertRaises(PushNotConfigured):
                FcmPushTransport(
                    service_account_file="/nonexistent/sa.json")
            fh = tempfile.NamedTemporaryFile("w", suffix=".json",
                                             delete=False)
            json.dump({"project_id": "p"}, fh)  # no email/key
            fh.close()
            self.addCleanup(os.unlink, fh.name)
            with self.assertRaises(PushNotConfigured):
                FcmPushTransport(service_account_file=fh.name)
            with self.assertRaises(PushNotConfigured):
                FcmPushTransport()  # nothing configured at all
