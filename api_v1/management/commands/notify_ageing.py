"""Daily ageing reminders: waiting work, daily cash, weekly backup.

Run once a day from cron / Render Cron, e.g. 07:00 Africa/Lagos:

    python manage.py notify_ageing

Safe to run more than once a day: dedupe is by date bucket, so a second
run the same day creates no duplicate notifications. This command is
meant to run in production; it sends reminders only and changes no
business records. See docs/NOTIFICATIONS_TECHNICAL.md.
"""
import json

from django.core.management.base import BaseCommand

from api_v1.ageing import run_ageing_reminders


class Command(BaseCommand):
    help = ("Remind receivers (+GM, +MD after escalation threshold) about "
            "work waiting too long; daily cash reminder to GM; weekly "
            "backup reminder to MD when NOOR_BACKUP_DUE_DAY matches today.")

    def add_arguments(self, parser):
        parser.add_argument("--threshold-hours", type=float, default=48,
                            help="Remind when waiting longer than this "
                                 "(default 48).")
        parser.add_argument("--escalation-hours", type=float, default=96,
                            help="Escalate to MD+GM when waiting longer "
                                 "than this (default 96).")
        parser.add_argument("--no-daily", action="store_true",
                            help="Skip the daily cash reminder to the GM.")
        parser.add_argument("--no-backup", action="store_true",
                            help="Skip the weekly backup reminder to the MD.")
        parser.add_argument("--dry-run", action="store_true",
                            help="Scan and print counts; send nothing.")

    def handle(self, *args, **opts):
        counts = run_ageing_reminders(
            threshold_hours=opts["threshold_hours"],
            escalation_hours=opts["escalation_hours"],
            include_daily=not opts["no_daily"],
            include_backup=not opts["no_backup"],
            dry_run=opts["dry_run"])
        self.stdout.write(json.dumps(counts, indent=2, sort_keys=True,
                                     default=str))
        summary = (f"ageing: scanned={counts['scanned']} "
                   f"reminders={counts['reminders']} "
                   f"escalations={counts['escalations']} "
                   f"daily_cash={counts['daily_cash']} "
                   f"backup_due={counts['backup_due']} "
                   f"notifications_created={counts['notifications_created']} "
                   f"errors={len(counts['errors'])}")
        if counts["errors"]:
            self.stdout.write(self.style.WARNING(summary))
            for error in counts["errors"]:
                self.stdout.write(self.style.WARNING(f"  error: {error}"))
        else:
            self.stdout.write(self.style.SUCCESS(summary))
