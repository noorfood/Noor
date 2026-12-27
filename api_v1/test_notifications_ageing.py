"""Ageing reminders + test_push command (fake clock, no FCM, no live).

Recipients are asserted on the Notification rows the core creates:
ageing_reminder (warning) = receiver (or role fallback) + GM;
ageing_escalation (critical) = receiver + MD only. Once per item+stage:
replay same day or next day must dedupe.
"""
import os
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from .ageing import run_ageing_reminders
from .models import ApiRecord, Notification

PW = "DemoPass123!"
# Tuesday 2026-12-22 09:00 Africa/Lagos (fake clock; never real now).
NOW = timezone.make_aware(datetime(2026, 12, 22, 9, 0))
MONDAY = timezone.make_aware(datetime(2026, 12, 21, 9, 0))


def make_user(username, role, store_type=None):
    from accounts.models import User
    user = User(username=username, full_name=username, role=role,
                store_type=store_type, status="active")
    user.set_password(PW)
    user.save()
    return user


def recipients(reference_part):
    return set(Notification.objects.filter(
        reference__contains=reference_part).values_list("user_id", flat=True))


class AgeingReminderTests(TestCase):
    def setUp(self):
        self.md = make_user("age_md", "md")
        self.gm = make_user("age_gm", "manager")
        self.raw = make_user("age_raw", "store_officer", "raw")
        self.finished = make_user("age_finished", "store_officer", "finished")
        self.sales = make_user("age_sales", "sales_manager")

    def waiting_record(self, reference, age_hours, status="pending",
                       payload=None, owner=None, owner_role="raw_store",
                       now=NOW):
        record = ApiRecord.objects.create(
            kind="handovers", reference=reference, status=status,
            payload=payload or {},
            owner_id=(owner or self.raw).pk, owner_role=owner_role)
        ApiRecord.objects.filter(pk=record.pk).update(
            created_at=now - timedelta(hours=age_hours))
        return record

    def test_reminder_after_48h_receiver_plus_gm_not_md_not_sender(self):
        rec = self.waiting_record("AGE-REMIND-1", 50,
                            payload={"recipient_id": self.finished.pk})
        counts = run_ageing_reminders(now=NOW, include_daily=False,
                                      include_backup=False)
        self.assertEqual(counts["reminders"], 1)
        self.assertEqual(counts["escalations"], 0)
        self.assertEqual(counts["errors"], [])
        self.assertEqual(recipients(f"api:handovers:{rec.pk}"),
                         {self.finished.pk, self.gm.pk})

    def test_same_day_replay_dedupes(self):
        rec = self.waiting_record("AGE-DEDUPE-1", 50,
                            payload={"recipient_id": self.finished.pk})
        run_ageing_reminders(now=NOW, include_daily=False,
                             include_backup=False)
        before = Notification.objects.filter(
            reference=f"api:handovers:{rec.pk}").count()
        self.assertGreater(before, 0)
        counts = run_ageing_reminders(now=NOW, include_daily=False,
                                      include_backup=False)
        after = Notification.objects.filter(
            reference=f"api:handovers:{rec.pk}").count()
        self.assertEqual(after, before)
        if counts["notifications_created"] is not None:
            self.assertEqual(counts["notifications_created"], 0)

    def test_escalation_after_96h_adds_md(self):
        rec = self.waiting_record("AGE-ESC-1", 100,
                            payload={"recipient_id": self.sales.pk})
        counts = run_ageing_reminders(now=NOW, include_daily=False,
                                      include_backup=False)
        self.assertEqual(counts["escalations"], 1)
        self.assertEqual(counts["reminders"], 0)  # escalation replaces it
        self.assertEqual(recipients(f"api:handovers:{rec.pk}"),
                         {self.sales.pk, self.md.pk})

    def test_young_and_finished_items_are_not_reminded(self):
        self.waiting_record("AGE-YOUNG-1", 10,
                            payload={"recipient_id": self.finished.pk})
        self.waiting_record("AGE-DONE-1", 200, status="received",
                            payload={"recipient_id": self.finished.pk})
        counts = run_ageing_reminders(now=NOW, include_daily=False,
                                      include_backup=False)
        self.assertEqual(counts["scanned"], 0)
        self.assertEqual(recipients("AGE-YOUNG-1"), set())
        self.assertEqual(recipients("AGE-DONE-1"), set())

    def test_role_fallback_when_no_receiver_named(self):
        rec = self.waiting_record("AGE-ROLE-1", 50, owner_role="finished_store")
        run_ageing_reminders(now=NOW, include_daily=False,
                             include_backup=False)
        self.assertEqual(recipients(f"api:handovers:{rec.pk}"),
                         {self.finished.pk, self.gm.pk})

    def test_daily_cash_to_gm_and_backup_to_md_on_configured_day(self):
        with mock.patch.dict(os.environ, {"NOOR_BACKUP_DUE_DAY": "monday"}):
            counts = run_ageing_reminders(now=MONDAY, include_daily=True)
            self.assertEqual(counts["daily_cash"], 1)
            self.assertEqual(counts["backup_due"], 1)
            self.assertEqual(recipients("daily-cash:2026-12-21"),
                             {self.gm.pk})
            self.assertEqual(recipients("backup:"), {self.md.pk})
            # Replay same day: no duplicates.
            run_ageing_reminders(now=MONDAY, include_daily=True)
            self.assertEqual(Notification.objects.filter(
                reference__contains="daily-cash:2026-12-21").count(), 1)
            self.assertEqual(Notification.objects.filter(
                reference__startswith="backup:").count(), 1)

    def test_no_backup_reminder_on_other_days_or_when_unset(self):
        with mock.patch.dict(os.environ, {"NOOR_BACKUP_DUE_DAY": "monday"}):
            counts = run_ageing_reminders(now=NOW, include_daily=False)
            self.assertEqual(counts["backup_due"], 0)  # NOW is Tuesday
        with mock.patch.dict(os.environ):
            os.environ.pop("NOOR_BACKUP_DUE_DAY", None)
            counts = run_ageing_reminders(now=MONDAY, include_daily=False)
            self.assertEqual(counts["backup_due"], 0)  # never guessed

    def test_dry_run_sends_nothing(self):
        self.waiting_record("AGE-DRY-1", 100,
                            payload={"recipient_id": self.finished.pk})
        counts = run_ageing_reminders(now=NOW, dry_run=True)
        self.assertEqual(counts["escalations"], 1)
        self.assertEqual(Notification.objects.count(), 0)

    def test_notify_ageing_command_smoke(self):
        out = StringIO()
        call_command("notify_ageing", dry_run=True, stdout=out)
        self.assertIn("ageing:", out.getvalue())


class TestPushCommandTests(TestCase):
    def setUp(self):
        self.gm = make_user("push_gm", "manager")

    @override_settings(NOOR_PRODUCTION=True)
    def test_refuses_in_production_without_flag(self):
        with self.assertRaises(CommandError):
            call_command("test_push", username="push_gm", stdout=StringIO())
        self.assertEqual(Notification.objects.count(), 0)

    def test_username_is_required(self):
        with self.assertRaises((CommandError, SystemExit)):
            call_command("test_push", stdout=StringIO())

    def test_unknown_user_is_an_error(self):
        with override_settings(NOOR_PRODUCTION=False):
            with mock.patch.dict(os.environ):
                os.environ.pop("NOOR_PRODUCTION", None)
                with self.assertRaises(CommandError):
                    call_command("test_push", username="nobody_here",
                                 stdout=StringIO())

    def test_not_configured_is_reported_honestly_without_fcm_env(self):
        out = StringIO()
        with override_settings(NOOR_PRODUCTION=False):
            with mock.patch.dict(os.environ):
                for key in ("NOOR_PRODUCTION", "FCM_PROJECT_ID",
                            "FCM_SERVICE_ACCOUNT_FILE", "FCM_SERVER_KEY"):
                    os.environ.pop(key, None)
                call_command("test_push", username="push_gm", stdout=out)
        self.assertIn("push_status=not_configured", out.getvalue())
        # In-app row still created, for that user only.
        self.assertEqual(recipients("test-push:push_gm"), {self.gm.pk})
