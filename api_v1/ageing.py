"""Ageing reminders for work that has been waiting too long.

One entry point, :func:`run_ageing_reminders`, meant to be run once a day
by cron / Render Cron (see ``manage.py notify_ageing`` and
``docs/NOTIFICATIONS_TECHNICAL.md``). It scans every "waiting" source,
defensively (a broken or missing source never stops the others), and asks
the notification core (``api_v1.notifications.notify_event``) to remind:

* older than ``threshold_hours`` (default 48h): ``ageing_reminder`` to the
  person who must act (the receiver), or to that job's role when no single
  receiver is named, plus the GM;
* older than ``escalation_hours`` (default 96h): ``ageing_escalation`` to
  the receiver/role plus GM and MD. Escalation replaces the plain reminder
  for that item on that day (never both).

It also sends, once per day, ``daily_cash_reminder`` to the GM, and, once
per week on the configured weekday, ``backup_due`` to the MD.

Dedupe: every call carries ``dedupe_suffix`` = the local date bucket
(``YYYY-MM-DD``; ISO week ``YYYY-Www`` for backup), so running this twice
on the same day -- or a cron retry -- creates no duplicate notifications.
The next day a still-waiting item is reminded again, once.

No money amounts or people's names are put in references; a reference is
only ``<source>:<record reference or id>``.
"""
import os
from datetime import datetime, time, timedelta

from django.apps import apps
from django.utils import timezone

# API role names (api_v1.auth.ROLES).
GM = "gm"
MD = "md"
VALID_ROLES = {"raw_store", "production", "finished_store",
               "sales_manager", "gm", "md"}

# Waiting sources: (label, app_label, model_name, waiting statuses,
#                   fallback role when no single receiver is named)
# Statuses are the real values on each model today; extra values
# (e.g. WarehouseDelivery "not_verified") are listed defensively so a
# future status is picked up without a code change here.
SOURCES = [
    ("api_record", "api_v1", "ApiRecord",
     ("pending", "waiting", "needs_review", "partially_received"), None),
    ("finished_handover", "bag_stock", "FinishedHandover",
     ("pending", "partial", "disputed"), "finished_store"),
    ("sales_goods_handover", "bag_stock", "SalesGoodsHandover",
     ("pending", "disputed"), "sales_manager"),
    ("production_transfer", "bag_stock", "ProductionTransfer",
     ("pending",), "production"),
    ("cleaning_job", "bag_stock", "CleaningJob",
     ("in_progress", "needs_review"), "raw_store"),
    ("money_handover", "commerce", "MoneyHandover",
     ("pending",), GM),
    ("warehouse_delivery", "finished_store", "WarehouseDelivery",
     ("pending", "not_verified"), "finished_store"),
]

_RECEIVER_ID_ATTRS = ("recipient_id", "receiver_id", "assigned_to_id",
                      "assignee_id")
_SENDER_ID_ATTRS = ("sent_by_id", "sender_id", "issued_by_id",
                    "recorded_by_id", "created_by_id")
_PAYLOAD_RECEIVER_KEYS = ("recipient_id", "receiver_id", "assigned_to_id")
_PAYLOAD_SENDER_KEYS = ("sender_id", "sent_by_id", "recorded_by_id")


def _notify_event():
    """Import the core lazily so this module loads before/without it."""
    from .notifications import notify_event
    return notify_event


def _user_model():
    try:
        return apps.get_model("accounts", "User")
    except LookupError:
        from django.contrib.auth import get_user_model
        return get_user_model()


def _resolve_user(user_id, cache):
    """User object for an id, or the raw id if it cannot be resolved.

    ``notify_event`` accepts either; an object is preferred so the core
    does not need to guess which user table an id came from.
    """
    if user_id in (None, ""):
        return None
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return user_id
    if uid not in cache:
        try:
            cache[uid] = _user_model().objects.filter(pk=uid).first() or uid
        except Exception:
            cache[uid] = uid
    return cache[uid]


def _payload(obj):
    payload = getattr(obj, "payload", None)
    return payload if isinstance(payload, dict) else {}


def _first_id(obj, attrs, payload_keys=()):
    for attr in attrs:
        value = getattr(obj, attr, None)
        if value not in (None, ""):
            return value
    payload = _payload(obj)
    for key in payload_keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _receiver_id(obj):
    return _first_id(obj, _RECEIVER_ID_ATTRS, _PAYLOAD_RECEIVER_KEYS)


def _sender_id(obj):
    sender = _first_id(obj, _SENDER_ID_ATTRS, _PAYLOAD_SENDER_KEYS)
    if sender in (None, ""):
        # ApiRecord: the owner created/sent it; they are not the receiver.
        sender = getattr(obj, "owner_id", None)
    return sender


def _fallback_role(label, obj, default_role):
    """Role that must act when no single receiver is named."""
    if label == "api_record":
        role = (getattr(obj, "owner_role", "") or "").strip()
        return role if role in VALID_ROLES else GM
    if label == "money_handover":
        # Route says who should confirm if the recipient is ever missing.
        return MD if getattr(obj, "route", "") == "gm_to_md" else GM
    return default_role or GM


def _created_at(obj):
    """When the waiting started, as an aware datetime, or None."""
    value = getattr(obj, "created_at", None) or getattr(obj, "date", None)
    if value is None:
        return None
    if isinstance(value, datetime):
        created = value
    else:  # plain date: waiting since the start of that day
        created = datetime.combine(value, time.min)
    if timezone.is_naive(created):
        created = timezone.make_aware(created, timezone.get_current_timezone())
    return created


def _reference(label, obj):
    ref = (getattr(obj, "reference", "") or "").strip()
    return f"{label}:{ref or obj.pk}"[:80]


def _notification_count():
    try:
        from .models import Notification
        return Notification.objects.count()
    except Exception:
        return None


def _waiting_items(label, app_label, model_name, statuses, cutoff):
    """Yield waiting objects older than ``cutoff`` from one source."""
    model = apps.get_model(app_label, model_name)
    fields = {f.name for f in model._meta.concrete_fields}
    qs = model.objects.all()
    if "status" in fields:
        qs = qs.filter(status__in=statuses)
    if "created_at" in fields:
        # Strictly older than the threshold: created before the cutoff.
        qs = qs.filter(created_at__lt=cutoff)
    # select_related is a nicety only; ids are read via *_id attributes.
    return list(qs.order_by("pk")[:1000])


def _backup_due_today(now_local, backup_due_day):
    """True when today is the configured weekly backup day.

    ``backup_due_day`` (or env ``NOOR_BACKUP_DUE_DAY``) is a weekday name
    ("monday".."sunday", case-insensitive, 3-letter forms accepted) or a
    number 0-6 with Monday=0. Unset/invalid means: no backup reminder --
    the day is an owner decision, never guessed here.
    """
    raw = backup_due_day
    if raw is None:
        raw = os.environ.get("NOOR_BACKUP_DUE_DAY", "")
    raw = str(raw or "").strip().lower()
    if not raw:
        return False
    names = ["monday", "tuesday", "wednesday", "thursday", "friday",
             "saturday", "sunday"]
    if raw.isdigit():
        return int(raw) == now_local.weekday() if int(raw) <= 6 else False
    return any(name.startswith(raw) and len(raw) >= 3
               and index == now_local.weekday()
               for index, name in enumerate(names))


def run_ageing_reminders(now=None, threshold_hours=48, escalation_hours=96,
                         include_daily=True, include_backup=True,
                         backup_due_day=None, dry_run=False):
    """Scan waiting work and send ageing / daily / backup reminders.

    ``now`` is injectable for tests (fake clock); naive values are taken
    as local time (Africa/Lagos). Returns a counts dict::

        {scanned, reminders, escalations, daily_cash, backup_due,
         notifications_created (int or None if the core does not say),
         errors: [...], by_source: {label: {scanned, reminders,
         escalations, errors}}, date_bucket, dry_run}

    ``reminders``/``escalations`` count items reminded (one
    ``notify_event`` call each); on a same-day replay the core dedupes,
    so ``notifications_created`` drops to 0 while item counts stay.
    One failing source or item is recorded in ``errors`` and never stops
    the rest. ``dry_run=True`` scans and counts but sends nothing.
    """
    if now is None:
        now = timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now, timezone.get_current_timezone())
    now_local = timezone.localtime(now)
    date_bucket = now_local.date().isoformat()
    reminder_cutoff = now - timedelta(hours=threshold_hours)
    escalation_cutoff = now - timedelta(hours=escalation_hours)

    counts = {"scanned": 0, "reminders": 0, "escalations": 0,
              "daily_cash": 0, "backup_due": 0,
              "notifications_created": 0, "errors": [], "by_source": {},
              "date_bucket": date_bucket, "dry_run": bool(dry_run)}
    created_known = True
    user_cache = {}

    def send(event, *, actor=None, sender=None, receiver=None, reference,
             extra_roles=(), dedupe_suffix, only_roles=None):
        # The MATRIX names ageing recipients ["actor", "gm"] /
        # ["actor", "gm", "md"]: the person who must act is passed as
        # actor (and as receiver, for meaning). extra_roles repeats
        # gm/md explicitly; the core dedupes recipients.
        # only_roles uses the core's targeted notify_roles helper
        # (backup_due is MD-only by spec, though MATRIX lists md+gm).
        nonlocal created_known
        if dry_run:
            return
        before = _notification_count()
        if only_roles:
            try:
                from .notifications import notify_roles
                notify_roles(list(only_roles), event, actor=actor,
                             sender=sender, receiver=receiver,
                             reference=reference, extra_users=[],
                             extra_roles=list(extra_roles),
                             dedupe_suffix=dedupe_suffix)
            except ImportError:
                _notify_event()(
                    event, actor=actor, sender=sender, receiver=receiver,
                    reference=reference, extra_users=[],
                    extra_roles=list(only_roles) + list(extra_roles),
                    dedupe_suffix=dedupe_suffix)
        else:
            _notify_event()(
                event, actor=actor, sender=sender, receiver=receiver,
                reference=reference, extra_users=[],
                extra_roles=list(extra_roles), dedupe_suffix=dedupe_suffix)
        after = _notification_count()
        if before is None or after is None:
            created_known = False
        else:
            # notify_event returns deduped rows too, so created is the
            # row-count difference (single daily cron; no concurrency).
            counts["notifications_created"] += max(after - before, 0)

    for label, app_label, model_name, statuses, default_role in SOURCES:
        source_counts = {"scanned": 0, "reminders": 0, "escalations": 0,
                         "errors": 0}
        counts["by_source"][label] = source_counts
        try:
            items = _waiting_items(label, app_label, model_name, statuses,
                                   reminder_cutoff)
        except Exception as exc:  # missing app/model/table: skip source
            source_counts["errors"] += 1
            counts["errors"].append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        for obj in items:
            try:
                created = _created_at(obj)
                if created is None or created >= reminder_cutoff:
                    continue
                source_counts["scanned"] += 1
                counts["scanned"] += 1
                receiver = _resolve_user(_receiver_id(obj), user_cache)
                sender = _resolve_user(_sender_id(obj), user_cache)
                extra_roles = []
                if receiver is None:
                    extra_roles.append(
                        _fallback_role(label, obj, default_role))
                if created < escalation_cutoff:
                    event = "ageing_escalation"
                    for role in (GM, MD):
                        if role not in extra_roles:
                            extra_roles.append(role)
                    source_counts["escalations"] += 1
                    counts["escalations"] += 1
                else:
                    event = "ageing_reminder"
                    if GM not in extra_roles:
                        extra_roles.append(GM)
                    source_counts["reminders"] += 1
                    counts["reminders"] += 1
                send(event, actor=receiver, sender=sender,
                     receiver=receiver, reference=_reference(label, obj),
                     extra_roles=extra_roles, dedupe_suffix=date_bucket)
            except Exception as exc:  # one bad item never stops the run
                source_counts["errors"] += 1
                counts["errors"].append(
                    f"{label}:{getattr(obj, 'pk', '?')}: "
                    f"{type(exc).__name__}: {exc}")

    if include_daily:
        try:
            send("daily_cash_reminder", receiver=None,
                 reference=f"daily-cash:{date_bucket}",
                 extra_roles=[GM], dedupe_suffix=date_bucket)
            counts["daily_cash"] = 1
        except Exception as exc:
            counts["errors"].append(
                f"daily_cash_reminder: {type(exc).__name__}: {exc}")

    if include_backup and _backup_due_today(now_local, backup_due_day):
        iso_year, iso_week, _ = now_local.date().isocalendar()
        week_bucket = f"{iso_year}-W{iso_week:02d}"
        try:
            send("backup_due", receiver=None,
                 reference=f"backup:{week_bucket}",
                 only_roles=[MD], dedupe_suffix=week_bucket)
            counts["backup_due"] = 1
        except Exception as exc:
            counts["errors"].append(
                f"backup_due: {type(exc).__name__}: {exc}")

    if not created_known or dry_run:
        counts["notifications_created"] = None
    return counts
