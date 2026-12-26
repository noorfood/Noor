"""Owner rule: no team/FYI notifications; only attention-required alerts
to the relevant person, each deep-linked to the real record."""
import itertools

from django.test import TestCase

from accounts.models import User

from .models import Notification
from .notifications import notify_event

_counter = itertools.count(1)


def make_user(role, store_type=None):
    n = next(_counter)
    return User.objects.create(
        username=f"rel{n}", full_name=f"Rel {n}", role=role,
        store_type=store_type, status="active", password_hash="x")


def notified_ids():
    return set(Notification.objects.values_list("user_id", flat=True))


class RelevantOnlyTests(TestCase):
    def setUp(self):
        self.md = make_user("md")
        self.gm = make_user("manager")
        self.raw = make_user("store_officer", "raw")
        self.finished = make_user("store_officer", "finished")
        self.production = make_user("production_officer")
        self.sm = make_user("sales_manager")
        self.sm2 = make_user("sales_manager")

    def test_issue_goods_notifies_receiver_only_not_team(self):
        rows = notify_event(
            "handover_waiting", actor=self.finished, sender=self.finished,
            receiver=self.sm, reference="api:sales-handovers:42",
            dedupe_suffix="waiting", payload={"resource": "sales-handovers"})
        self.assertEqual([r.user_id for r in rows], [self.sm.pk])
        self.assertEqual(notified_ids(), {self.sm.pk})
        row = rows[0]
        self.assertEqual(row.payload["resource"], "sales-handovers")
        self.assertEqual(row.payload["record_id"], 42)
        self.assertEqual(row.payload["action"], "waiting")
        self.assertEqual(row.deep_link, "noor://sales-handovers/42")
        self.assertEqual(row.screen, "handover_detail")

    def test_team_and_fyi_events_never_notify(self):
        for event in ("team_event", "production_recorded",
                      "finished_recorded", "direct_sale_recorded",
                      "target_progress", "config_changed"):
            rows = notify_event(
                event, actor=self.production, sender=self.production,
                receiver=self.finished, extra_roles=("gm", "md"),
                reference=f"api:x:{event}", dedupe_suffix="recorded")
            self.assertEqual(rows, [], event)
        self.assertEqual(Notification.objects.count(), 0)

    def test_flag_warning_gm_only_critical_md_only(self):
        rows = notify_event(
            "needs_review", actor=self.production, sender=self.production,
            receiver=self.production, extra_roles=("gm",),
            reference="bag_stock:milling_record:7",
            dedupe_suffix="flour_warning",
            payload={"flag_level": "warning"})
        self.assertEqual([r.user_id for r in rows], [self.gm.pk])
        rows = notify_event(
            "needs_review", actor=self.production, sender=self.production,
            receiver=self.production, extra_roles=("md",),
            reference="bag_stock:milling_record:8",
            dedupe_suffix="low_flour", payload={"flag_level": "critical"})
        self.assertEqual([r.user_id for r in rows], [self.md.pk])

    def test_money_waiting_receiver_only_no_gm_broadcast(self):
        rows = notify_event(
            "money_waiting", actor=self.sm, sender=self.sm,
            receiver=self.gm, extra_roles=("gm",),
            reference="api:money-handovers:9", dedupe_suffix="waiting")
        self.assertEqual([r.user_id for r in rows], [self.gm.pk])

    def test_correction_request_md_only_decision_requester_only(self):
        rows = notify_event(
            "correction_requested", actor=self.raw, sender=self.raw,
            receiver=self.raw, extra_roles=("md", "gm"),
            reference="api:record_correction:3", dedupe_suffix="requested")
        self.assertEqual([r.user_id for r in rows], [self.md.pk])
        rows = notify_event(
            "correction_decided", actor=self.md, sender=self.raw,
            receiver=self.raw, extra_users=(self.raw,),
            reference="api:record_correction:3", dedupe_suffix="approved")
        self.assertEqual([r.user_id for r in rows], [self.raw.pk])
        self.assertEqual(rows[0].payload["record_id"], 3)

    def test_bran_pending_gm_only_decided_recorder_only(self):
        # Stage 3: generic bran_event suppressed; specific events only.
        self.assertEqual(notify_event(
            "bran_event", actor=self.raw, sender=self.raw, receiver=self.raw,
            extra_roles=("gm",), reference="api:bran_collection:5",
            dedupe_suffix="recorded"), [])
        rows = notify_event(
            "bran_confirm_needed", actor=self.raw, sender=self.raw,
            reference="api:bran_collection:5",
            dedupe_suffix="pending_gm")
        self.assertEqual([r.user_id for r in rows], [self.gm.pk])
        rows = notify_event(
            "bran_decided", actor=self.gm, sender=self.raw, receiver=self.raw,
            extra_users=(self.raw,), reference="api:bran_collection:5",
            dedupe_suffix="confirmed")
        self.assertEqual([r.user_id for r in rows], [self.raw.pk])

    def test_staff_changed_person_only_not_md_self(self):
        rows = notify_event(
            "staff_changed", actor=self.md, sender=self.md,
            receiver=self.sm, extra_users=(self.sm,), extra_roles=("md",),
            reference=f"api:staff:{self.sm.pk}", dedupe_suffix="created")
        self.assertEqual([r.user_id for r in rows], [self.sm.pk])

    def test_actor_never_self_notified(self):
        rows = notify_event(
            "handover_accepted", actor=self.sm, sender=self.finished,
            receiver=self.sm, reference="api:sales-handovers:42",
            dedupe_suffix="accepted")
        self.assertEqual([r.user_id for r in rows], [self.finished.pk])
