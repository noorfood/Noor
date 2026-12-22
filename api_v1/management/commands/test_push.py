"""Send one test notification to one named user, and say honestly
whether a push actually went out.

    python manage.py test_push --username demo_gm

Refuses in production (``NOOR_PRODUCTION=True``) unless
``--allow-production`` is given explicitly. The notification goes to
that user only (no role extras). ``push_status`` is printed exactly as
the notification core reports it: ``not_configured`` when FCM env
(``FCM_PROJECT_ID`` + ``FCM_SERVICE_ACCOUNT_FILE``) is missing,
``no_device`` when the user has no registered push token, ``sent`` or
``failed`` otherwise. The in-app notification row is still created in
every case, so polling shows it even when push cannot. No FCM key is
ever read from the repo; configuration is environment only.
"""
import os
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def _is_production():
    if getattr(settings, "NOOR_PRODUCTION", False):
        return True
    return os.environ.get("NOOR_PRODUCTION", "").strip().lower() in (
        "1", "true", "yes")


def _fcm_configured():
    return bool(os.environ.get("FCM_PROJECT_ID", "").strip()
                and (os.environ.get("FCM_SERVICE_ACCOUNT_FILE", "").strip()
                     or os.environ.get("FCM_SERVER_KEY", "").strip()))


def _push_status(result):
    """Extract push_status from whatever shape the core returns.

    The core returns a list of Notification rows, each with
    ``push_status``; dict shapes are handled defensively too.
    """
    status = getattr(result, "push_status", None)
    if isinstance(status, str) and status:
        return status
    if isinstance(result, dict):
        for key in ("push_status", "push", "status"):
            value = result.get(key)
            if isinstance(value, str) and value:
                return value
        for key in ("results", "notifications", "recipients"):
            value = result.get(key)
            if isinstance(value, (list, tuple)) and value:
                status = _push_status(value[0])
                if status:
                    return status
    if isinstance(result, (list, tuple)) and result:
        return _push_status(result[0])
    return None


class Command(BaseCommand):
    help = ("Send a test_push notification to one user only and print "
            "the honest push_status (not_configured/no_device/sent/failed).")

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True,
                            help="Username of the one user to notify.")
        parser.add_argument("--allow-production", action="store_true",
                            help="Allow running when NOOR_PRODUCTION=True.")

    def handle(self, *args, **opts):
        if _is_production() and not opts["allow_production"]:
            raise CommandError(
                "Refusing test_push in production (NOOR_PRODUCTION=True). "
                "Re-run with --allow-production only if you really mean "
                "to send a test notification to a live user.")
        from api_v1 import auth as A
        user = A.find_user(opts["username"])
        if user is None:
            raise CommandError(f"No user with username {opts['username']!r}.")
        try:
            from api_v1.notifications import notify_event
        except ImportError as exc:
            raise CommandError(
                f"Notification core is not available: {exc}") from exc
        # Unique dedupe suffix: a test must never be deduped away.
        result = notify_event(
            "test_push", actor=user, sender=None, receiver=user,
            reference=f"test-push:{user.username}",
            extra_users=[], extra_roles=[],
            dedupe_suffix=uuid.uuid4().hex)
        status = _push_status(result)
        if status is None:
            if isinstance(result, (list, tuple)) and not result:
                # No row created: inactive user, or the user muted the
                # non-critical "system" category. Say so, do not guess.
                status = "no_notification_created"
            else:
                # Core did not report one: say what env can prove.
                status = "unknown" if _fcm_configured() else "not_configured"
        self.stdout.write(f"username={user.username}")
        self.stdout.write(f"push_status={status}")
        self.stdout.write(f"fcm_configured={_fcm_configured()}")
        self.stdout.write(f"result={result!r}")
        if status == "sent":
            self.stdout.write(self.style.SUCCESS(
                "Test push sent. Check the phone."))
        elif status == "not_configured":
            self.stdout.write(self.style.WARNING(
                "Push not configured: set FCM_PROJECT_ID and "
                "FCM_SERVICE_ACCOUNT_FILE in the environment (never in "
                "the repo). The in-app notification was still created; "
                "the app will see it by polling."))
        elif status == "no_device":
            self.stdout.write(self.style.WARNING(
                "User has no registered device push token. Log in on "
                "the app once so it registers, then retry. The in-app "
                "notification was still created."))
        elif status == "no_notification_created":
            self.stdout.write(self.style.WARNING(
                "No notification row was created: the user is inactive, "
                "or muted the non-critical system category. Nothing "
                "was sent."))
        else:
            self.stdout.write(self.style.WARNING(
                f"Push status is {status!r}; see result above. The "
                "in-app notification was still created."))
