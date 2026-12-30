"""Task 7: reviewer-only decision notifications, accurate unread badge,
offline catch-up (list ?since=/?unread=1 + push re-send on register/login).

Fictional users only; push transport is faked, no network.
"""
import itertools
import json
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User

from .models import Device, Notification
from .notifications import (
    MATRIX, deactivate_user_devices, notify_event, notify_user,
    register_device, resend_unread_push, unread_count,
)

PW = "FictionalPass123!"
_counter = itertools.count(1)


def make_user(role, store_type=None, password=False):
    n = next(_counter)
    u = User(username=f"t7user{n}", full_name=f"T7 {n}", role=role,
             store_type=store_type, status="active")
    if password:
        u.set_password(PW)
    else:
        u.password_hash = "x"
    u.save()
    return u


class FakeTransport:
    def __init__(self):
        self.sent = []

    def send(self, token, title, body, data):
        self.sent.append((token, title, body, dict(data)))


class SenderExcludedTests(TestCase):
    def setUp(self):
        self.md = make_user("md")
        self.gm = make_user("manager")
        self.raw = make_user("store_officer", "raw")
        self.finished = make_user("store_officer", "finished")
        self.prod = make_user("production_officer")

    def ids(self, rows):
        return [r.user_id for r in rows]

    def test_expense_needs_no_decision_notification(self):
        # MD expenses are complete on record: the old approval and
        # decided events notify nobody, ever.
        for event in ("expense_approval_needed", "expense_decided"):
            rows = notify_event(
                event, actor=self.gm, sender=self.gm,
                receiver=self.gm, extra_users=(self.gm, self.raw),
                extra_roles=("md",), reference="api:expenses:1",
                dedupe_suffix="approval")
            self.assertEqual(rows, [], event)
        self.assertNotIn("expense_approval_needed", MATRIX)
        self.assertNotIn("expense_decided", MATRIX)

    def test_correction_sender_excluded_md_and_other_party_notified(self):
        rows = notify_event(
            "correction_requested", actor=self.raw, sender=self.raw,
            receiver=self.finished,
            extra_users=(self.raw, self.finished),
            extra_roles=("md", "gm"), reference="api:record_correction:1",
            dedupe_suffix="requested")
        # Sarah 2026-12-29: other party is notified on correction
        # request; sender is not. (Was: MD only.)
        self.assertEqual(sorted(self.ids(rows)),
                         sorted([self.md.pk, self.finished.pk]))

    def test_needs_review_warning_gm_critical_md_sender_excluded(self):
        rows = notify_event(
            "needs_review", actor=self.prod, sender=self.prod,
            receiver=self.prod, extra_users=(self.prod,),
            extra_roles=("gm",), reference="api:milling-records:1",
            dedupe_suffix="warning")
        self.assertEqual(self.ids(rows), [self.gm.pk])
        rows = notify_event(
            "needs_review", actor=self.prod, sender=self.prod,
            receiver=self.prod, extra_users=(self.prod, self.gm),
            extra_roles=("md",), reference="api:milling-records:2",
            dedupe_suffix="critical")
        self.assertEqual(self.ids(rows), [self.md.pk])
        # Sender holds the reviewer role: still excluded (no self-review
        # notification), even though the actor is somebody else.
        rows = notify_event(
            "needs_review", actor=self.prod, sender=self.gm,
            extra_roles=("gm",), reference="api:milling-records:3",
            dedupe_suffix="warning")
        self.assertEqual(rows, [])

    def test_other_reviewer_events_sender_excluded(self):
        cases = [
            ("warehouse_waiting_verification", self.finished, [self.gm.pk]),
            ("bran_confirm_needed", self.raw, [self.gm.pk]),
            ("credit_override_requested", self.raw, [self.md.pk]),
            ("merge_suggestion", self.raw, [self.md.pk]),
            ("discrepancy", self.raw, [self.gm.pk, self.md.pk]),
            ("cleaning_count_difference", self.raw, [self.gm.pk]),
            ("damaged_decision_needed", self.finished,
             [self.md.pk, self.gm.pk]),
        ]
        for i, (event, sender, expected) in enumerate(cases):
            rows = notify_event(
                event, actor=sender, sender=sender, receiver=sender,
                extra_users=(sender, self.prod),
                reference=f"api:x:{i}", dedupe_suffix="t7")
            self.assertEqual(self.ids(rows), expected, event)
            self.assertNotIn(sender.pk, self.ids(rows), event)

    def test_outcome_events_still_tell_sender(self):
        rows = notify_event(
            "correction_decided", actor=self.md, sender=self.raw,
            receiver=self.raw, extra_users=(self.raw,),
            reference="api:record_correction:1", dedupe_suffix="approved")
        self.assertEqual(self.ids(rows), [self.raw.pk])

    def test_targeted_helper_still_never_sender(self):
        self.assertEqual(notify_user(
            self.raw, "needs_review", sender=self.raw,
            reference="api:x:9"), [])


class UnreadAttentionTests(TestCase):
    def setUp(self):
        self.sm = make_user("sales_manager", password=True)
        self.md = make_user("md", password=True)
        self.gm = make_user("manager", password=True)

    def login(self, user, device_id="t7-dev"):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": user.username, "password": PW,
             "device_id": device_id}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r

    def hdr(self, token):
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def seed_rows(self):
        now = timezone.now()
        a = Notification.objects.create(
            user_id=self.sm.pk, title="Waiting", kind="handover_waiting",
            deep_link="noor://sales-handovers/1", screen="handover_detail",
            payload={"resource": "sales-handovers", "record_id": 1})
        b = Notification.objects.create(
            user_id=self.sm.pk, title="Waiting 2", kind="money_waiting")
        # Phantom rows: suppressed FYI + read_at stamped but is_read False.
        Notification.objects.create(
            user_id=self.sm.pk, title="FYI", kind="team_event")
        Notification.objects.create(
            user_id=self.sm.pk, title="FYI2", kind="production_recorded")
        Notification.objects.create(
            user_id=self.sm.pk, title="Stamped", kind="handover_waiting",
            is_read=False, read_at=now)
        Notification.objects.create(
            user_id=self.sm.pk, title="Read", kind="handover_accepted",
            is_read=True, read_at=now)
        Notification.objects.create(
            user_id=self.md.pk, title="Other", kind="needs_review")
        return a, b

    def test_unread_count_attention_only_everywhere(self):
        a, b = self.seed_rows()
        self.assertEqual(unread_count(self.sm.pk), 2)
        token = self.login(self.sm).json()["data"]["access"]
        r = self.client.get("/api/v1/notifications/", **self.hdr(token))
        body = r.json()
        self.assertEqual(body["unread_count"], 2)
        self.assertEqual(body["notifications_unread"], 2)
        self.assertEqual(body["catch_up"]["unread_count"], 2)
        self.assertEqual(body["catch_up"]["total"], 4)  # attention only
        self.assertEqual({d["id"] for d in body["data"]},
                         {a.pk, b.pk,
                          Notification.objects.get(title="Stamped").pk,
                          Notification.objects.get(title="Read").pk})
        r = self.client.get("/api/v1/auth/me/", **self.hdr(token))
        self.assertEqual(r.json()["data"]["notifications_unread"], 2)
        self.assertEqual(r.json()["data"]["unread_count"], 2)
        r = self.client.get("/api/v1/custody/me/", **self.hdr(token))
        self.assertEqual(r.json()["data"]["notifications_unread"], 2)
        r = self.client.get("/api/v1/dashboards/sales-manager/",
                            **self.hdr(token))
        self.assertEqual(
            r.json()["data"]["quick_counts"]["notifications_unread"], 2)

    def test_since_and_unread_catch_up(self):
        a, b = self.seed_rows()
        token = self.login(self.sm).json()["data"]["access"]
        # unread only
        r = self.client.get("/api/v1/notifications/?unread=1",
                            **self.hdr(token))
        body = r.json()
        self.assertEqual([d["id"] for d in body["data"]], [b.pk, a.pk])
        self.assertTrue(body["catch_up"]["unread_only"])
        self.assertEqual(body["catch_up"]["total"], 2)
        self.assertEqual(body["catch_up"]["returned"], 2)
        self.assertFalse(body["catch_up"]["has_more"])
        self.assertEqual(body["catch_up"]["latest_id"],
                         Notification.objects.get(title="Read").pk)
        # since id (exclusive): reconnect with last seen id
        r = self.client.get(f"/api/v1/notifications/?since={a.pk}&unread=1",
                            **self.hdr(token))
        self.assertEqual([d["id"] for d in r.json()["data"]], [b.pk])
        self.assertEqual(r.json()["catch_up"]["since"], str(a.pk))
        # since ISO datetime
        past = (timezone.now() - timedelta(hours=1)).isoformat()
        r = self.client.get("/api/v1/notifications/",
                            {"since": past, "unread": "1"},
                            **self.hdr(token))
        self.assertEqual({d["id"] for d in r.json()["data"]}, {a.pk, b.pk})
        future = (timezone.now() + timedelta(hours=1)).isoformat()
        r = self.client.get("/api/v1/notifications/",
                            {"since": future}, **self.hdr(token))
        self.assertEqual(r.json()["data"], [])
        self.assertEqual(r.json()["catch_up"]["total"], 0)
        # invalid since is a plain 422, not a 500 / silent all-rows
        r = self.client.get("/api/v1/notifications/?since=banana",
                            **self.hdr(token))
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("since", r.json()["fields"])

    def test_read_and_read_all_recount_no_phantom(self):
        a, b = self.seed_rows()
        token = self.login(self.sm).json()["data"]["access"]
        r = self.client.post(f"/api/v1/notifications/{a.pk}/read/",
                             data="{}", content_type="application/json",
                             **self.hdr(token))
        self.assertEqual(r.json()["data"]["unread_count"], 1)
        read_at = Notification.objects.get(pk=a.pk).read_at
        self.assertIsNotNone(read_at)
        # Re-read is idempotent: same stamp, same count.
        r = self.client.post(f"/api/v1/notifications/{a.pk}/read/",
                             data="{}", content_type="application/json",
                             **self.hdr(token))
        self.assertEqual(r.json()["data"]["unread_count"], 1)
        self.assertEqual(Notification.objects.get(pk=a.pk).read_at, read_at)
        # Another user's notification cannot be read.
        other = Notification.objects.get(user_id=self.md.pk)
        r = self.client.post(f"/api/v1/notifications/{other.pk}/read/",
                             data="{}", content_type="application/json",
                             **self.hdr(token))
        self.assertEqual(r.status_code, 404)
        r = self.client.post("/api/v1/notifications/read-all/",
                             data="{}", content_type="application/json",
                             **self.hdr(token))
        body = r.json()["data"]
        self.assertEqual(body["unread_count"], 0)
        self.assertEqual(body["notifications_unread"], 0)
        self.assertGreaterEqual(body["marked_read"], 4)  # incl. FYI rows
        self.assertEqual(unread_count(self.sm.pk), 0)
        r = self.client.get("/api/v1/notifications/?unread=1",
                            **self.hdr(token))
        self.assertEqual(r.json()["data"], [])
        self.assertEqual(r.json()["unread_count"], 0)

    def test_md_expense_notifies_gm_not_md_sender(self):
        # Sarah 2026-12-30: only MD records expenses; GM is told for
        # history, MD is not notified about his own record and no
        # approval-needed notification is raised.
        md_token = self.login(self.md).json()["data"]["access"]
        r = self.client.post("/api/v1/expenses/", data=json.dumps(
            {"amount": "60000", "description": "Fictional expense",
             "date": timezone.localdate().isoformat(),
             "receipt_attachment_id": "att-1"}),
            content_type="application/json", **self.hdr(md_token))
        self.assertIn(r.status_code, (200, 201), r.content)
        # 2026-12-30d: GM is not notified about expenses at all.
        self.assertFalse(Notification.objects.filter(
            user_id=self.gm.pk, kind="expense_recorded").exists())
        self.assertFalse(Notification.objects.filter(
            kind="expense_approval_needed").exists())
        self.assertFalse(Notification.objects.filter(
            user_id=self.md.pk, kind="expense_recorded").exists())

class CatchUpPushTests(TestCase):
    def setUp(self):
        self.sm = make_user("sales_manager", password=True)
        self.finished = make_user("store_officer", "finished")

    def test_register_device_resends_unread_generic_deep_link(self):
        # Created while offline / no device: row exists, push no_device.
        rows = notify_event(
            "handover_waiting", actor=self.finished, sender=self.finished,
            receiver=self.sm, reference="api:sales-handovers:7",
            dedupe_suffix="waiting",
            title="Secret Name sent 50000", body="Secret Name 50000",
            payload={"resource": "sales-handovers", "record_id": 7,
                     "amount": "50000"}, transport=FakeTransport())
        row = rows[0]
        self.assertEqual(row.push_status, "no_device")
        fake = FakeTransport()
        dev = register_device(self.sm, "phone-1",
                              push_token="tok-1", platform="android",
                              transport=fake)
        self.assertEqual(dev.catch_up["sent"], 1)
        self.assertEqual(dev.catch_up["unread_count"], 1)
        self.assertEqual(len(fake.sent), 1)
        token, title, body, data = fake.sent[0]
        self.assertEqual(token, "tok-1")
        self.assertEqual(title, MATRIX["handover_waiting"]["title"])
        self.assertNotIn("Secret", title + body + str(data))
        self.assertNotIn("50000", title + body + str(data))
        self.assertEqual(data["notification_id"], str(row.pk))
        self.assertEqual(data["deep_link"], "noor://sales-handovers/7")
        self.assertEqual(data["catch_up"], "1")
        row.refresh_from_db()
        self.assertEqual(row.push_status, "sent")
        # Routine re-register, same active token: no repeat spam.
        fake2 = FakeTransport()
        dev = register_device(self.sm, "phone-1", push_token="tok-1",
                              transport=fake2)
        self.assertEqual(fake2.sent, [])
        self.assertEqual(dev.catch_up["attempted"], 0)
        # Token rotation: new device token gets the unread row again.
        fake3 = FakeTransport()
        dev = register_device(self.sm, "phone-1", push_token="tok-2",
                              transport=fake3)
        self.assertEqual([s[0] for s in fake3.sent], ["tok-2"])
        self.assertEqual(dev.catch_up["sent"], 1)

    def test_resend_skips_read_suppressed_and_old(self):
        now = timezone.now()
        keep = Notification.objects.create(
            user_id=self.sm.pk, title="Keep", kind="money_waiting",
            push_status="failed", deep_link="noor://money-handovers/3",
            screen="money_detail",
            payload={"resource": "money-handovers", "record_id": 3})
        Notification.objects.create(
            user_id=self.sm.pk, title="Read", kind="money_waiting",
            is_read=True, read_at=now, push_status="failed")
        Notification.objects.create(
            user_id=self.sm.pk, title="FYI", kind="team_event",
            push_status="failed")
        old = Notification.objects.create(
            user_id=self.sm.pk, title="Old", kind="money_waiting",
            push_status="failed")
        Notification.objects.filter(pk=old.pk).update(
            created_at=now - timedelta(days=31))
        register_device(self.sm, "phone-1", push_token="tok-1",
                        catch_up=False)
        fake = FakeTransport()
        result = resend_unread_push(self.sm, transport=fake)
        self.assertEqual(result["notification_ids"], [keep.pk])
        self.assertEqual(result["sent"], 1)
        self.assertEqual(fake.sent[0][3]["deep_link"],
                         "noor://money-handovers/3")

    def test_login_reactivates_device_and_resends_unread(self):
        register_device(self.sm, "phone-1", push_token="tok-1",
                        catch_up=False)
        deactivate_user_devices(self.sm.pk)
        row = Notification.objects.create(
            user_id=self.sm.pk, title="Waiting", kind="handover_waiting",
            push_status="no_device",
            deep_link="noor://sales-handovers/9",
            screen="handover_detail",
            payload={"resource": "sales-handovers", "record_id": 9})
        fake = FakeTransport()
        with override_settings(NOOR_PUSH_TRANSPORT=fake):
            r = self.client.post("/api/v1/auth/login/", data=json.dumps(
                {"username": self.sm.username, "password": PW,
                 "device_id": "phone-1"}),
                content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["unread_count"], 1)
        self.assertEqual(data["user"]["notifications_unread"], 1)
        self.assertEqual(data["catch_up"]["sent"], 1)
        self.assertEqual([s[0] for s in fake.sent], ["tok-1"])
        self.assertEqual(fake.sent[0][3]["notification_id"], str(row.pk))
        dev = Device.objects.get(user_id=self.sm.pk, device_id="phone-1")
        self.assertTrue(dev.is_active)
        row.refresh_from_db()
        self.assertEqual(row.push_status, "sent")

    def test_patch_devices_me_resends_and_reports_catch_up(self):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": self.sm.username, "password": PW,
             "device_id": "phone-1"}), content_type="application/json")
        token = r.json()["data"]["access"]
        Notification.objects.create(
            user_id=self.sm.pk, title="Waiting", kind="money_waiting",
            push_status="no_device", deep_link="noor://money-handovers/4",
            screen="money_detail",
            payload={"resource": "money-handovers", "record_id": 4})
        fake = FakeTransport()
        with override_settings(NOOR_PUSH_TRANSPORT=fake):
            r = self.client.patch("/api/v1/devices/me/", data=json.dumps(
                {"device_id": "phone-1", "push_token": "tok-9",
                 "platform": "android"}), content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["unread_count"], 1)
        self.assertEqual(data["catch_up"]["sent"], 1)
        self.assertEqual([s[0] for s in fake.sent], ["tok-9"])
        self.assertEqual(fake.sent[0][1], MATRIX["money_waiting"]["title"])
