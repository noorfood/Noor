"""Needs-action vs read state (owner 2026-12-27 screenshots).

Decided money/correction/expense items leave Needs your action and the
unread badge; opening a notification or Read All marks read only and
decides nothing; undecided items stay needs_action.
"""
import itertools
import json
from datetime import date

from django.utils import timezone

from django.test import TestCase

from accounts.models import User
from commerce.models import MoneyHandover
from pricing.models import OperationalExpense

from .models import Notification, RecordCorrection
from .notifications import notification_needs_action, unread_count

PW = "FictionalPass123!"
_counter = itertools.count(1)


def make_user(role, store_type=None):
    n = next(_counter)
    u = User(username=f"nauser{n}", full_name=f"NA {n}", role=role,
             store_type=store_type, status="active")
    u.set_password(PW)
    u.save()
    return u


class NeedsActionReadTests(TestCase):
    def setUp(self):
        self.md = make_user("md")
        self.gm = make_user("manager")
        self.sm = make_user("sales_manager")
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": self.md.username, "password": PW}),
            content_type="application/json")
        self.token = r.json()["data"]["access"]
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}

    def notify(self, user, kind, resource, rid):
        return Notification.objects.create(
            user_id=user.pk, title=kind, kind=kind,
            reference=f"api:{resource}:{rid}",
            payload={"resource": resource, "record_id": rid})

    def test_decided_money_leaves_needs_action_and_badge(self):
        m = MoneyHandover.objects.create(
            date=date.today(), sender=self.gm, recipient=self.md,
            route="gm_to_md", method="cash", amount=5000,
            status="pending")
        n = self.notify(self.md, "money_waiting", "money-handovers", m.pk)
        self.assertTrue(notification_needs_action(n))
        self.assertEqual(unread_count(self.md.pk), 1)
        MoneyHandover.objects.filter(pk=m.pk).update(status="confirmed", decided_by=self.md, decided_at=timezone.now())
        self.assertFalse(notification_needs_action(n))
        # Decided is not auto-read (2026-12-30): unread stays until
        # the person opens it, but it leaves Needs action.
        self.assertEqual(unread_count(self.md.pk), 1)
        n.refresh_from_db()
        self.assertFalse(n.is_read)

    def test_decided_correction_leaves_and_expense_never_waits(self):
        c = RecordCorrection.objects.create(
            requested_by_id=self.gm.pk, resource="expenses", record_id=1,
            requested_change="x", status="pending")
        # Complete on record even if created as legacy pending.
        e = OperationalExpense.objects.create(
            date=date.today(), description="Fuel", amount=1000,
            recorded_by=self.md, status="pending")
        self.assertEqual(e.status, "approved")
        nc = self.notify(self.md, "correction_requested",
                         "record-corrections", c.pk)
        # A stale expense-approval row from an old server never
        # needs action and never counts in the unread badge.
        ne = self.notify(self.md, "expense_approval_needed",
                         "expenses", e.pk)
        self.assertFalse(notification_needs_action(ne))
        self.assertEqual(unread_count(self.md.pk), 1)
        c.status = "rejected"
        c.save()
        self.assertFalse(notification_needs_action(nc))
        self.assertEqual(unread_count(self.md.pk), 1)

    def test_open_marks_read_but_decides_nothing(self):
        m = MoneyHandover.objects.create(
            date=date.today(), sender=self.gm, recipient=self.md,
            route="gm_to_md", method="cash", amount=5000,
            status="pending")
        n = self.notify(self.md, "money_waiting", "money-handovers", m.pk)
        r = self.client.get(f"/api/v1/notifications/{n.pk}/", **self.auth)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()["data"]
        self.assertTrue(body["is_read"])
        self.assertEqual(body["unread_count"], 0)
        self.assertTrue(body["needs_action"])  # still undecided
        m.refresh_from_db()
        self.assertEqual(m.status, "pending")

    def test_read_all_marks_read_decides_nothing_undecided_stays(self):
        m = MoneyHandover.objects.create(
            date=date.today(), sender=self.gm, recipient=self.md,
            route="gm_to_md", method="cash", amount=5000,
            status="pending")
        n = self.notify(self.md, "money_waiting", "money-handovers", m.pk)
        r = self.client.post("/api/v1/notifications/read-all/",
                             data="{}", content_type="application/json",
                             **self.auth)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["unread_count"], 0)
        n.refresh_from_db()
        self.assertTrue(n.is_read)
        self.assertTrue(notification_needs_action(n))
        m.refresh_from_db()
        self.assertEqual(m.status, "pending")
        # List shows needs_action flag consistent with record status.
        r = self.client.get("/api/v1/notifications/", **self.auth)
        rows = r.json()["data"]
        row = [x for x in rows if x["id"] == n.pk][0]
        self.assertTrue(row["needs_action"])
        self.assertEqual(row["record_status"], "pending")
        self.assertFalse(row["decided"])
