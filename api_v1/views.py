"""One dispatcher for all registry endpoints + special handlers.
Error format (brief 10.1): {code, message, fields, request_id}.
Pagination: cursor (base64 of last id), limit<=100, filters status/from/to/product/person/q.
Writes honour Idempotency-Key and run enforcement.py service checks
(custody transitions, partial caps, credit limit, proof thresholds, version).
PIN/thumbprint signing was removed 2026-12-27; legacy signing fields
and headers are ignored, and the legacy signing/PIN endpoints answer
410 Gone (code signing_removed). Thumbprint unlock is login-only and
device-side; the server never requires it."""
import base64, hashlib, json, secrets, uuid
from datetime import date
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from . import auth as A
from .models import (ApiRecord, Attachment, Device, ExportJob, IdempotencyRecord,
                     Notification, PasswordResetRequest)
from .registry import ENDPOINTS
from .serializers import serialize
from . import enforcement as E
from . import signing as S
from .sync_push_storage import replay_sync_batch, validate_attachment, AttachmentValidationError

SIGN_METHODS = frozenset()  # signing removed; no methods exist
STATUS_BY_ACTION = {"accept": "received", "dispute": "needs_review", "resolve": "resolved",
                    "verify": "delivered", "return": "returned", "suspend": "suspended",
                    "dismiss": "dismissed", "reinstate": "active", "read": "read"}

# ---- notification wiring ---------------------------------------------------
# Core lives in api_v1/notifications.py (notify_event + device registry).
# Imported lazily to avoid circulars; every call is log-and-swallow so a
# push/in-app failure never fails the business action. A savepoint keeps a
# notification DB error from poisoning an outer transaction.
import logging as _logging
_log = _logging.getLogger(__name__)


def _notify(event, **kw):
    try:
        from django.db import transaction as _tx
        from .notifications import notify_event
        with _tx.atomic():
            return notify_event(event, **kw)
    except ImportError:
        _log.warning("notifications core unavailable; dropped %s", event)
        return None
    except Exception:
        _log.exception("notification failed: %s", event)
        return None


def _device_call(name, *args, **kw):
    """Call a core device-registry function. Returns (ok, result);
    (False, None) means the caller should use the direct Device fallback."""
    try:
        from django.db import transaction as _tx
        from . import notifications as _core
        fn = getattr(_core, name)
        with _tx.atomic():
            return True, fn(*args, **kw)
    except ImportError:
        _log.warning("notifications core unavailable; device fallback for %s", name)
        return False, None
    except Exception:
        _log.exception("device registry call failed: %s", name)
        return False, None


def _deactivate_devices(user_id):
    return _device_call("deactivate_user_devices", user_id)[1]


def _unread_count(user):
    """Unread attention badge (core definition; no phantom FYI/read_at)."""
    try:
        from .notifications import unread_count
        return unread_count(user.pk)
    except Exception:
        return Notification.objects.filter(
            user_id=user.pk, is_read=False, read_at__isnull=True).count()


def _needs_action_count(user):
    try:
        from .notifications import needs_action_count
        return needs_action_count(user.pk)
    except Exception:
        return 0


def _notifications_catch_up(request, user, role):
    """GET notifications list body + catch_up meta (offline reconnect).

    Attention rows only (suppressed FYI kinds never shown/counted),
    newest first. ``?unread=1`` = unread only. ``?since=`` = only rows
    after that point: a notification id (preferred, exact) or an ISO
    datetime/date (exclusive; naive = Africa/Lagos server time).
    Returns (items, catch_up_meta) or (None, error_response).
    """
    from .notifications import (attention_notifications,
                                notification_needs_action)
    qs = attention_notifications(user.pk)
    _filter = str(request.GET.get("filter") or "").strip().lower()
    needs_only = _filter in ("needs_action", "needs-action",
                             "action") or str(
        request.GET.get("needs_action") or "").strip().lower() in (
            "1", "true", "yes", "y")
    unread_only = _filter == "unread" or str(
        request.GET.get("unread")
        or request.GET.get("unread_only") or "").strip().lower() \
        in ("1", "true", "yes", "y")
    if unread_only and not needs_only:
        qs = qs.filter(is_read=False, read_at__isnull=True)
    since_raw = str(request.GET.get("since")
                    or request.GET.get("since_id") or "").strip()
    if since_raw:
        if since_raw.isdigit():
            qs = qs.filter(id__gt=int(since_raw))
        else:
            from datetime import datetime, time as _time
            from django.utils import timezone as _tz
            from django.utils.dateparse import parse_date, parse_datetime
            dt = parse_datetime(since_raw[:-1] + "+00:00"
                                if since_raw.endswith(("Z", "z"))
                                else since_raw)
            if dt is None:
                d = parse_date(since_raw)
                if d is not None:
                    dt = datetime.combine(d, _time.min)
            if dt is None:
                return None, err(
                    422, "validation_failed",
                    "since must be a notification id or an ISO date/time.",
                    {"since": ["Use the last notification id you saw, "
                               "or an ISO date/time."]})
            if _tz.is_naive(dt):
                dt = _tz.make_aware(dt)
            qs = qs.filter(created_at__gt=dt)
    rows = list(qs[:2000])
    if needs_only:
        rows = [o for o in rows if notification_needs_action(o)]
    total = len(rows) if needs_only else qs.count()
    latest = attention_notifications(user.pk).first()
    unread = _unread_count(user)
    meta = {"since": since_raw or None, "unread_only": unread_only,
            "filter": ("needs_action" if needs_only else
                       "unread" if unread_only else "all"),
            "total": total, "unread_count": unread,
            "needs_action_count": _needs_action_count(user),
            "notifications_unread": unread,
            "latest_id": latest.pk if latest else None,
            "latest_created_at": (latest.created_at.isoformat()
                                  if latest and latest.created_at else None)}
    return [serialize(o, role, user=user) for o in rows], meta


def _user_by_id(uid):
    if uid in (None, ""):
        return None
    try:
        return A.user_model().objects.filter(pk=int(uid)).first()
    except (TypeError, ValueError):
        return None


def _party(obj, *id_fields):
    """Resolve a party user from an object's *_id fields (or ApiRecord owner)."""
    if obj is None:
        return None
    for f in id_fields:
        uid = getattr(obj, f, None)
        if uid:
            return _user_by_id(uid)
    return None


def _sender_of(obj):
    return _party(obj, "sent_by_id", "sender_id", "recorded_by_id",
                  "requested_by_id", "issued_by_id", "owner_id", "created_by_id")


def _receiver_of(obj, data=None):
    data = data or {}
    for k in ("recipient_id", "receiver_id", "recipient", "receiver"):
        if data.get(k):
            u = _user_by_id(data[k])
            if u:
                return u
    return _party(obj, "recipient_id", "receiver_id")


def _amount_of(data, obj=None):
    for k in ("amount", "total_amount", "total", "credit_amount", "balance"):
        if (data or {}).get(k) is not None:
            try:
                return float(data[k])
            except (TypeError, ValueError):
                pass
    v = getattr(obj, "amount", None)
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _config_changed(user, reference, payload):
    # MD receipt: the MD who set it gets the confirmation (incl. set-cost).
    # Cost values are never put in the payload/body.
    from django.utils import timezone as _tz
    _notify("config_changed", actor=user, sender=user, receiver=user,
            extra_users=(user,), extra_roles=("md",), reference=reference,
            dedupe_suffix=f"set:{_tz.now().isoformat()}", payload=payload)


def _get_preferences(user):
    """No /notifications/preferences/ route exists in the registry, so
    preferences ride on the notifications list payload + read action data.
    Stored as NotificationPreference rows (category -> enabled, default
    enabled; critical categories ignore a disabled preference in core)."""
    prefs = {}
    try:
        from .notifications import MATRIX
        prefs = {entry["category"]: True for entry in MATRIX.values()}
    except Exception:
        pass
    try:
        from .models import NotificationPreference
        for row in NotificationPreference.objects.filter(user_id=user.pk):
            if row.category in prefs:
                prefs[row.category] = bool(row.enabled)
        return prefs
    except Exception:
        _log.exception("reading notification preferences failed")
    rec = ApiRecord.objects.filter(kind="notification-preferences",
                                   owner_id=user.pk).order_by("-id").first()
    if rec:
        prefs.update(rec.payload or {})
    return prefs


def _save_preferences(user, prefs):
    if not isinstance(prefs, dict):
        return _get_preferences(user)
    try:
        from django.db import transaction as _tx
        from .models import NotificationPreference
        with _tx.atomic():
            for category, enabled in prefs.items():
                NotificationPreference.objects.update_or_create(
                    user_id=user.pk, category=str(category)[:60],
                    defaults={"enabled": bool(enabled)})
    except Exception:
        _log.exception("saving notification preferences failed")
        merged = {**_get_preferences(user), **prefs}
        rec = ApiRecord.objects.filter(kind="notification-preferences",
                                       owner_id=user.pk).order_by("-id").first()
        if rec is None:
            ApiRecord.objects.create(kind="notification-preferences",
                                     reference=f"user:{user.pk}",
                                     payload=merged, owner_id=user.pk)
        else:
            rec.payload = merged
            rec.save(update_fields=["payload", "updated_at"])
    return _get_preferences(user)




def _notify_credit_blocked(ep, data, user, role):
    amount = data.get("credit_amount", data.get("amount_on_credit",
                        data.get("amount", data.get("balance"))))
    digest = hashlib.sha256(json.dumps(
        {"user": user.pk, "resource": ep["resource"], "amount": str(amount),
         "customer": str(data.get("customer_id") or data.get("customer") or ""),
         "date": date.today().isoformat()},
        sort_keys=True).encode()).hexdigest()[:16]
    reference = str(data.get("reference") or
                    f"api:credit_blocked:{user.pk}:{ep['resource']}:{digest}")
    payload = {"resource": ep["resource"], "amount": str(amount),
               "customer": data.get("customer_id") or data.get("customer")}
    _notify("credit_blocked", actor=user, sender=user, receiver=user,
            extra_users=(user,), extra_roles=("md",), reference=reference,
            dedupe_suffix=digest, payload=payload)
    _notify("credit_override_requested", actor=user, sender=user, receiver=None,
            extra_roles=("md",), reference=reference,
            dedupe_suffix=f"override:{digest}", payload=payload)


def _notify_create(ep, data, user, role, obj):
    """Generic create/config hook for resources not covered by a service
    (the API create path bypasses services, so this fires exactly once)."""
    res = ep["resource"]
    ref = f"api:{res}:{getattr(obj, 'pk', '')}"
    payload = {"resource": res, "record_id": getattr(obj, "pk", None)}
    if res == "warehouse-deliveries":
        _notify("warehouse_waiting_verification", actor=user, sender=user,
                receiver=None, extra_roles=("gm",), reference=ref,
                dedupe_suffix="waiting", payload=payload)
    elif res == "raw-receipts":
        # Procurement incoming alerts the MD, who sets the price per
        # bag for that procurement in Decisions (2026-12-30d).
        _notify("procurement_waiting_price", actor=user, sender=user,
                receiver=None, extra_roles=("md",), reference=ref,
                dedupe_suffix="waiting_price",
                payload={**payload, "material": getattr(obj, "material_type", ""),
                         "bags": getattr(obj, "num_bags", None),
                         "supplier": getattr(obj, "supplier", ""),
                         "status": "pending",
                         "status_label": "Waiting for MD to set price",
                         "action": "set_price"})
    elif res == "expenses":
        # Only MD records expenses; complete on record, no approval
        # step and nobody else is notified (GM sees no expenses).
        amount = _amount_of(data, obj)
        _notify("expense_recorded", actor=user, sender=user,
                receiver=user, extra_roles=("md",), reference=ref,
                dedupe_suffix="recorded",
                payload={**payload, "amount": str(amount)})
    elif res == "corrections":
        receiver = None
        handover = getattr(obj, "handover", None)
        if handover is not None:
            receiver = (_user_by_id(getattr(handover, "recipient_id", None))
                        if getattr(handover, "sender_id", None) == user.pk
                        else _user_by_id(getattr(handover, "sender_id", None)))
        _notify("correction_requested", actor=user, sender=user,
                receiver=receiver, extra_roles=("md",), reference=ref,
                dedupe_suffix="requested", payload=payload)
    elif res in ("prices", "commissions", "cost-rates", "credit-limits",
                 "thresholds"):
        _config_changed(user, ref, {**payload, "kind": res})
    elif res == "targets":
        _config_changed(user, ref, {**payload, "kind": "target"})
        sm = _party(obj, "sales_manager_id") or _user_by_id(
            data.get("sales_manager_id") or data.get("sales_manager"))
        if sm is not None:
            from django.utils import timezone as _tz
            _notify("target_progress", actor=user, sender=user, receiver=sm,
                    extra_users=(sm,), reference=ref,
                    dedupe_suffix=f"set:{_tz.now().isoformat()}",
                    payload={**payload, "target_qty": data.get("target_qty")})
    elif res == "direct-sales":
        pass  # GM direct sale completes on save: no review notification.
    elif res == "reported-sales":
        _notify("team_event", actor=user, sender=user, receiver=None,
                extra_roles=("gm",), reference=ref, dedupe_suffix="recorded",
                payload=payload)
    elif res == "distributions":
        _notify("team_event", actor=user, sender=user,
                receiver=_receiver_of(obj, data), extra_roles=("gm",),
                reference=ref, dedupe_suffix="recorded", payload=payload)
    elif res == "bran":
        pass  # bran received is a record, not a notification (owner rule)
    elif res == "stock-adjustments":
        _notify("needs_review", actor=user, sender=user, receiver=None,
                extra_roles=("md",), reference=ref, dedupe_suffix="requested",
                payload=payload)
    elif res == "team-members":
        _notify("team_event", actor=user, sender=user, receiver=None,
                extra_roles=("gm",), reference=ref, dedupe_suffix="recorded",
                payload=payload)
    elif res == "customers":
        phone = str(data.get("phone") or "").strip()
        duplicate = bool(data.get("duplicate_phone") or
                         data.get("possible_duplicate") or
                         data.get("merge_suggestion"))
        if not duplicate and phone:
            duplicate = any(
                str((r.payload or {}).get("phone") or "").strip() == phone
                for r in ApiRecord.objects.filter(kind="customers")
                .exclude(pk=getattr(obj, "pk", None))[:200])
        if duplicate:
            _notify("merge_suggestion", actor=user, sender=user, receiver=user,
                    extra_users=(user,), extra_roles=("md",), reference=ref,
                    dedupe_suffix="duplicate_phone",
                    payload={**payload, "phone": phone})
    elif res == "daily-records":
        _notify("team_event", actor=user, sender=user, receiver=None,
                extra_roles=("gm",), reference=ref, dedupe_suffix="recorded",
                payload=payload)
    elif res in ("production-handovers", "finished-handovers",
                 "sales-handovers", "direct-sales-issues"):
        _notify("handover_waiting", actor=user, sender=user,
                receiver=_receiver_of(obj, data), reference=ref,
                dedupe_suffix="waiting", payload=payload)
    elif res == "money-handovers":
        _notify("money_waiting", actor=user, sender=user,
                receiver=_receiver_of(obj, data), reference=ref,
                dedupe_suffix="waiting", payload=payload)
        if getattr(obj, "confirmation_flag", "") == "shortfall":
            _notify("money_disputed", actor=user, sender=user,
                    receiver=_receiver_of(obj, data), extra_roles=("md",),
                    reference=ref, dedupe_suffix="expected_shortfall",
                    payload={**payload, "confirmation_flag": "shortfall",
                             "expected_amount": str(obj.expected_amount),
                             "amount": str(obj.amount)})
    elif res == "milling-records":
        _notify("production_recorded", actor=user, sender=user, receiver=user,
                extra_roles=("gm",), reference=ref, dedupe_suffix="recorded",
                payload=payload)
    elif res == "packaging-records":
        _notify("finished_recorded", actor=user, sender=user, receiver=user,
                extra_roles=("gm",), reference=ref, dedupe_suffix="recorded",
                payload=payload)
    elif res == "store-counts":
        counted = getattr(obj, "counted_packs", None)
        recorded = getattr(obj, "recorded_balance", None)
        if counted is not None and recorded is not None and counted != recorded:
            _notify("discrepancy", actor=user, sender=user, receiver=user,
                    extra_roles=("gm", "md"), reference=ref,
                    dedupe_suffix="count_difference",
                    payload={**payload, "counted_packs": counted,
                             "recorded_balance": recorded})


def _notify_action(ep, action, data, user, role, pid, parent, created=None):
    """Generic action hook: outcome events go to the original sender
    (sender=parent recorded_by/sent_by, receiver=actor)."""
    res = ep["resource"]
    ref = f"api:{res}:{pid}"
    sender = _sender_of(parent)
    payload = {"resource": res, "action": action}
    created_pk = getattr(created, "pk", "")
    if action == "verify" and res == "warehouse-deliveries":
        decision = str(data.get("decision") or data.get("status") or "").lower()
        not_verified = (data.get("verified") is False or decision in
                        ("rejected", "not_verified", "disputed", "dispute",
                         "failed", "difference"))
        _notify("warehouse_not_verified" if not_verified else "warehouse_verified",
                actor=user, sender=sender, receiver=user,
                extra_users=(sender,) if sender else (),
                reference=ref, dedupe_suffix="not_verified" if not_verified else "verified",
                payload=payload)
    elif action == "cost":
        from django.utils import timezone as _tz
        _notify("config_changed", actor=user, sender=user, receiver=user,
                extra_users=(user,), extra_roles=("md",), reference=ref,
                dedupe_suffix=f"cost:{_tz.now().isoformat()}",
                payload={**payload, "kind": "set_cost"})
    elif action == "accept":
        _notify("handover_accepted", actor=user, sender=sender, receiver=user,
                reference=ref, dedupe_suffix="accepted", payload=payload)
    elif action == "dispute":
        _notify("handover_disputed", actor=user, sender=sender, receiver=user,
                extra_roles=("gm",), reference=ref, dedupe_suffix="disputed",
                payload=payload)
    elif action == "resolve":
        receiver = _receiver_of(parent, data)
        parties = tuple(u for u in (sender, receiver) if u is not None)
        _notify("handover_accepted", actor=user, sender=sender,
                receiver=receiver, extra_users=parties, reference=ref,
                dedupe_suffix="resolved", payload=payload)
    elif action in ("return", "reject"):
        if res in ("production-handovers", "finished-handovers",
                   "sales-handovers", "direct-sales-issues"):
            _notify("handover_returned", actor=user, sender=sender,
                    receiver=user, reference=ref,
                    dedupe_suffix="returned",
                    payload={**payload,
                             "reason": str(data.get("reason") or
                                           data.get("note") or "")[:300]})
        elif res == "money-handovers":
            _notify("money_returned", actor=user, sender=sender,
                    receiver=user, reference=ref,
                    dedupe_suffix="returned",
                    payload={**payload,
                             "reason": str(data.get("reason") or
                                           data.get("note") or "")[:300]})
        else:
            _notify("returns_waiting", actor=user, sender=sender,
                    receiver=_receiver_of(parent, data), reference=ref,
                    dedupe_suffix=f"returned:{created_pk}", payload=payload)
    elif action == "returns" and res == "finished-handovers":
        _notify("returns_waiting", actor=user, sender=sender,
                receiver=_receiver_of(parent, data), reference=ref,
                dedupe_suffix=f"returned:{created_pk}", payload=payload)
    elif action == "returns" and res == "cleaning-jobs":
        issued = getattr(parent, "issued_bags", None)
        clean = data.get("clean_bags")
        differ = bool(data.get("counts_differ")) or (
            clean is not None and issued is not None
            and str(clean) != str(issued))
        if data.get("is_final") and differ:
            # One notification per person: _close_cleaning_job (called by
            # _after_action) is the single sender of this event; do not
            # also fire here or GM/MD get duplicates.
            pass
    elif action == "receipts" and res == "finished-handovers":
        packs = getattr(parent, "packs", None)
        received = data.get("received_packs", data.get("packs",
                            data.get("received_qty")))
        try:
            received_n = float(received) if received is not None else None
            packs_n = float(packs) if packs is not None else None
        except (TypeError, ValueError):
            received_n = packs_n = None
        if data.get("dispute") or (data.get("is_final") and received_n is not None
                                   and packs_n is not None and received_n < packs_n):
            ev, extra = "handover_disputed", ("gm",)
        elif data.get("is_final") or (received_n is not None and packs_n is not None
                                      and received_n >= packs_n):
            ev, extra = "handover_accepted", ()
        else:
            ev, extra = "handover_partial", ()
        _notify(ev, actor=user, sender=sender, receiver=user, extra_roles=extra,
                reference=ref, dedupe_suffix=f"receipt:{created_pk}",
                payload=payload)
    elif action == "receipts" and res == "money-handovers":
        route = getattr(parent, "route", "")
        _notify("money_confirmed", actor=user, sender=sender, receiver=user,
                extra_roles=("md",) if route == "gm_to_md" else (),
                reference=ref, dedupe_suffix=f"receipt:{created_pk}",
                payload=payload)
    elif action == "flags" and res == "money-handovers":
        _notify("money_disputed", actor=user, sender=sender, receiver=user,
                extra_roles=("md",), reference=ref,
                dedupe_suffix=f"flag:{created_pk}", payload=payload)
    elif action == "flags":
        _notify("needs_review", actor=user, sender=sender, receiver=None,
                extra_roles=("md",),
                reference=ref, dedupe_suffix=f"flag:{created_pk}",
                payload=payload)
    elif action == "messages":
        receiver = _receiver_of(parent, data)
        if receiver is not None and receiver.pk == user.pk:
            receiver = sender
        _notify("team_event", actor=user, sender=user, receiver=receiver,
                extra_users=(receiver,) if receiver else (), reference=ref,
                dedupe_suffix=f"message:{created_pk}", payload=payload)
    elif action == "decision" and res == "corrections":
        _notify("correction_decided", actor=user, sender=sender, receiver=user,
                extra_users=(sender,) if sender else (), reference=ref,
                dedupe_suffix=f"decided:{data.get('decision', '')}",
                payload={**payload, "decision": data.get("decision")})
    elif action == "decision" and res == "stock-adjustments":
        _notify("stock_adjustment_decided", actor=user, sender=sender,
                receiver=sender,
                extra_users=(sender,) if sender else (), reference=ref,
                dedupe_suffix=f"decided:{data.get('decision', '')}",
                payload={**payload, "record_id": pid,
                         "decision": data.get("decision")})
    elif action == "decision":
        _notify("team_event", actor=user, sender=sender, receiver=user,
                extra_users=(sender,) if sender else (), reference=ref,
                dedupe_suffix=f"decided:{data.get('decision', '')}",
                payload={**payload, "decision": data.get("decision")})
    elif action == "payments":
        _notify("team_event", actor=user, sender=user, receiver=None,
                extra_roles=("gm",),
                reference=ref, dedupe_suffix=f"payment:{created_pk}",
                payload=payload)
    elif action == "results":
        _notify("team_event", actor=user, sender=user, receiver=None,
                extra_roles=("gm",), reference=ref,
                dedupe_suffix=f"result:{created_pk}", payload=payload)



def err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message, "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}; body.update(extra)
    return JsonResponse(body, status=status)


def body_of(request):
    if request.method in ("GET",): return {}
    if request.content_type and "multipart" in request.content_type:
        return dict(request.POST)
    try:
        data = json.loads(request.body or b"{}")
    except Exception:
        return {}
    # Every write contract is a JSON object; a list/scalar body is
    # invalid input (dispatch rejects it 422 before handlers run).
    return data if isinstance(data, dict) else {}


def _malformed_json_body(request):
    """True when a write carries a non-empty body that is not a JSON
    object. Such a body must be refused, never silently treated as {}
    (that let garbage bodies perform no-field actions, and crashed
    some handlers with a 500). Multipart uploads are exempt."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    if request.content_type and "multipart" in request.content_type:
        return False
    raw = request.body or b""
    if not raw.strip():
        return False
    try:
        return not isinstance(json.loads(raw), dict)
    except Exception:
        return True


def bound_model(ep):
    if not ep.get("model"): return None
    try: return apps.get_model(ep["model"])
    except (LookupError, ValueError): return None


def paginate(request, items):
    try: limit = min(max(int(request.GET.get("limit", 50)), 1), 100)
    except ValueError: limit = 50
    cursor = request.GET.get("cursor", "")
    start = 0
    if cursor:
        try: start = int(base64.urlsafe_b64decode(cursor + "==").decode())
        except Exception: start = 0
    page = items[start:start + limit]
    nxt = base64.urlsafe_b64encode(str(start + limit).encode()).decode().rstrip("=") if start + limit < len(items) else None
    return page, {"next_cursor": nxt, "limit": limit,
                  "count": len(page), "total": len(items)}


def filtered_qs(request, model):
    qs = model.objects.all()
    fields = {f.name for f in model._meta.concrete_fields}
    if "status" in fields and request.GET.get("status"):
        # App filter labels arrive as "Pending" / "Waiting for your
        # decision" / "Part received" etc. Normalise to the stored
        # status words, or the pending list comes back empty while
        # the count says 9 waiting (Sarah 2026-12-30d).
        _alias = {"waiting": "pending",
                  "waiting_for_your_decision": "pending",
                  "needs_action": "pending",
                  "needs_your_action": "pending",
                  "part_received": "partial",
                  "part_accepted": "partial",
                  "partly_received": "partial",
                  "needs_review": "disputed",
                  "accepted": "received"}
        _choices = {c[0] for c in
                    model._meta.get_field("status").choices or []}
        _statuses = []
        for s in request.GET["status"].split(","):
            s = s.strip().lower().replace(" ", "_").replace("-", "_")
            if not s or s in ("all", "any"):
                continue
            if s not in _choices and s in _alias:
                s = _alias[s]
            _statuses.append(s)
        if _statuses:
            qs = qs.filter(status__in=_statuses)
    if "cost_status" in fields and request.GET.get("cost"):
        if request.GET["cost"] == "pending":
            qs = qs.exclude(cost_status="approved")
        else:
            qs = qs.filter(cost_status=request.GET["cost"])
    if "role" in fields and request.GET.get("role"): qs = qs.filter(role=request.GET["role"])
    date_field = next((f for f in ("date", "created_at", "timestamp") if f in fields), None)
    # Month filter (2026-12-30 item 5): ?month=YYYY-MM on history/list
    # endpoints; past months remain available, nothing erased.
    if date_field and request.GET.get("month"):
        from .changes_20261230 import parse_month as _pm
        _b = _pm(request.GET["month"])
        if _b:
            _f = model._meta.get_field(date_field)
            if _f.get_internal_type() == "DateTimeField":
                # __lte=<last day> is midnight at its start and drops
                # the whole last day; use < first of next month.
                from datetime import timedelta as _td
                qs = qs.filter(**{f"{date_field}__gte": _b[0],
                                  f"{date_field}__lt": _b[1] + _td(days=1)})
            else:
                qs = qs.filter(**{f"{date_field}__gte": _b[0],
                                  f"{date_field}__lte": _b[1]})
    # An unparseable from/to is ignored like other bad query params;
    # passing it to the ORM raised ValidationError (500 on targets/).
    from django.utils.dateparse import parse_date, parse_datetime
    for param, lookup in (("from", "gte"), ("to", "lte")):
        value = request.GET.get(param)
        if date_field and value and (parse_date(value[:10])
                                     or parse_datetime(value)):
            qs = qs.filter(**{f"{date_field}__{lookup}": value})
    for param, cand in (("product", ("material_type", "material", "product_size")),
                        ("person", ("supplier", "cleaner", "buyer_name", "full_name"))):
        f = next((c for c in cand if c in fields), None)
        if f and request.GET.get(param): qs = qs.filter(**{f"{f}__icontains": request.GET[param]})
    if request.GET.get("q"):
        from django.db.models import Q
        q = Q()
        for f in model._meta.concrete_fields:
            if f.get_internal_type() in ("CharField", "TextField"):
                q |= Q(**{f"{f.name}__icontains": request.GET["q"]})
        if q: qs = qs.filter(q)
    # select_related every FK so serialising a page is one query,
    # not one per row per person field (2026-12-29d 7).
    _fks = [f.name for f in model._meta.concrete_fields
            if f.is_relation and f.many_to_one]
    if _fks:
        qs = qs.select_related(*_fks)
    return qs.order_by("-pk")[:500]


def generic_qs(ep, user, role):
    qs = ApiRecord.objects.filter(kind=ep["resource"])
    if role not in ("md", "gm"):
        qs = qs.filter(owner_id=user.pk) if ep["resource"] not in (
            "customers", "cleaners", "suppliers", "products", "pack-sizes") else qs
    return qs[:500]


def _plain_error(e):
    """Never surface raw DB constraint/field text to staff (Stage 4)."""
    msg = str(e)
    low = msg.lower()
    if "packs_positive" in low or "packs" in low and "constraint" in low:
        return "Enter the number of packs (more than zero)."
    if "cannot assign" in low:
        return "Check the fields and try again."
    if "constraint" in low or "unique" in low or "violated" in low:
        return "That record could not be saved. Check the figures and try again."
    if "_" in msg and " " not in msg.strip():
        return "Check the fields and try again."
    return msg[:200]


def create_bound(model, payload, user, parent_id=None):
    """Create a real model row from payload: only known fields, auto-fill
    actor FKs + date. Raises ValidationError with field messages."""
    fields = {f.name: f for f in model._meta.concrete_fields}
    DENY = {"status","decided_by","decided_at","confirmed_by","confirmed_at","is_locked",
            "resolved_by","resolved_at","decision_by","returned_by","returned_at",
            "sender","sent_by","created_by","approved_by","cost_approved_by",
            "review_status","reviewed_by","reviewed_at","review_note","decision_note",
            "md_notes","confirmed_by_name","confirm_note","resolution_note",
            "received_by","officer",
            # Receiver-confirmed figures are set only by the accept /
            # confirm actions, never by the sender on create (a create
            # carrying received_quantity made remaining go negative).
            "received_bags","received_packs","received_quantity",
            "confirmed_bags","return_confirmed_qty","return_confirmed_by",
            "return_confirmed_at"}
    payload = dict(payload or {})
    if model.__name__ == "FinishedStoreCount":
        payload.setdefault("counted_at", timezone.now().isoformat())
        if not str(payload.get("scope") or "").strip():
            payload["scope"] = "Store shelves"
    if model.__name__ == "SalesPerson" and \
            str(payload.get("channel") or "").lower() not in ("promoter", "driver"):
        raise ValidationError({"channel": [
            "Choose whether this member is a promoter or a driver."]})
    if model.__name__ == "BranReceipt":
        # Bran given from production, recorded by store officer: accept
        # app field names, store canonical model fields.
        if "material_type" not in payload and payload.get("material"):
            payload["material_type"] = payload["material"]
        if "qty_sacks" not in payload:
            for _a in ("bags", "qty", "quantity", "sacks"):
                if payload.get(_a) is not None:
                    payload["qty_sacks"] = payload[_a]; break
        if "notes" not in payload and payload.get("note"):
            payload["notes"] = payload["note"]
    kwargs = {}
    for k, v in payload.items():
        # Normalise FK spellings (decided_by_id) so denied server-owned
        # fields cannot be smuggled in with an _id suffix.
        base = k[:-3] if k.endswith("_id") else k
        if base in DENY: continue
        if base == "recorded_by" and getattr(user,"role",None) != "md": continue
        if base in ("cost_per_bag","total_cost","landed_cost","cost_status") and getattr(user,"role",None) != "md": continue
        if k in fields and k not in ("id", "password_hash", "plain_password"):
            if fields[k].is_relation: kwargs[f"{k}_id"] = v
            else: kwargs[k] = v
        elif k.endswith("_id") and k[:-3] in fields:
            kwargs[k] = v
    for name, f in fields.items():
        if name in kwargs or f"{name}_id" in kwargs: continue
        if f.is_relation and f.related_model is A.user_model() and name not in (
                "decided_by", "confirmed_by", "resolved_by", "decision_by",
                "returned_by", "approved_by", "cost_approved_by", "reviewed_by"):
            # Decision/confirmation FKs stay empty until the decision happens;
            # auto-filling them breaks model constraints (e.g. money handover
            # pending must have no decider, direct sale confirmer must be MD).
            kwargs[f"{name}_id"] = user.pk
        elif name in ("date", "effective_from") and not f.null:
            kwargs[name] = date.today().isoformat()
        elif name == "year" and not f.null:
            kwargs[name] = date.today().year
    if parent_id:
        for name, f in fields.items():
            if f.is_relation and f"{name}_id" not in kwargs and name not in kwargs:
                try:
                    kwargs[f"{name}_id"] = int(parent_id); break
                except (TypeError, ValueError): pass
    obj = model(**kwargs)
    obj.full_clean(exclude=[f.name for f in model._meta.concrete_fields if f.auto_created])
    obj.save()
    return obj



# ---- handover recipient binding (owner 2026-12-25) -----------------------
# Staff-to-staff handovers go to a fixed target role. The app locks the
# recipient in when only one active staff member holds that role; the
# server does the same: omitted recipient + exactly one active candidate
# -> bind them; omitted + several -> 422 choose recipient; a supplied
# recipient whose role does not match the target role -> 422. Member
# creation elsewhere (customers/cleaners/suppliers/warehouse receivers/
# bran customers) is untouched.
HANDOVER_TARGET_ROLES = {
    "production-handovers": ("production",),          # raw -> production
    "finished-handovers": ("finished_store",),        # production -> finished
    "sales-handovers": ("sales_manager", "gm"),       # finished -> SM/GM
    "direct-sales-issues": ("gm", "md"),              # finished -> GM/MD only
}
HANDOVER_ROLE_LABELS = {
    "production": "production officer",
    "finished_store": "finished-goods store officer",
    "sales_manager": "sales manager",
    "gm": "general manager",
    "md": "MD",
}


def _bind_handover_recipient(ep, data, user, role):
    """Validate/bind recipient for handover creates. Returns an error
    response or None; on success data['recipient_id'] is set."""
    res = ep["resource"]
    if res == "money-handovers":
        # SM -> GM, GM -> MD; route follows the sender, never the client.
        if role == "sales_manager":
            targets, route = ("gm",), "sales_to_gm"
        elif role == "gm":
            targets, route = ("md",), "gm_to_md"
        else:
            return None  # role gate upstream already refused others
        if data.get("route") and data["route"] != route:
            return err(422, "validation_failed",
                       "Money route does not match your role.",
                       {"route": ["Invalid route for your role."]})
        data.setdefault("route", route)
    elif res in HANDOVER_TARGET_ROLES:
        targets = HANDOVER_TARGET_ROLES[res]
        _want_role = str(data.get("recipient_role") or "").strip().lower()
        if _want_role:
            if _want_role not in targets:
                return err(422, "validation_failed",
                           "Recipient role is not valid for this handover.",
                           {"recipient_role": [
                               "Choose a valid recipient role."]})
            targets = (_want_role,)
            data["recipient_role"] = _want_role
    else:
        return None
    label = " or ".join(HANDOVER_ROLE_LABELS[r] for r in targets)
    supplied = None
    for k in ("recipient_id", "recipient", "receiver_id", "receiver"):
        v = data.get(k)
        if isinstance(v, dict):
            v = v.get("id")
        if v not in (None, ""):
            supplied = v
            break
    if supplied is not None:
        recip = _user_by_id(supplied)
        if recip is None:
            return err(422, "validation_failed", "Recipient not found.",
                       {"recipient": ["Recipient not found."]})
        if recip.pk == user.pk or not (set(A.roles_of(recip)) & set(targets)) \
                or A.user_status(recip) != "active":
            return err(422, "validation_failed",
                       f"Recipient must be an active {label}.",
                       {"recipient": [f"Choose an active {label}."]})
        data["recipient_id"] = recip.pk
        return None
    candidates = [u for u in A.user_model().objects.filter(status="active")
                  if u.pk != user.pk
                  and set(A.roles_of(u)) & set(targets)]
    if len(candidates) == 1:
        data["recipient_id"] = candidates[0].pk
        return None
    if not candidates:
        return err(422, "validation_failed",
                   f"No active {label} to receive this.",
                   {"recipient": [f"No active {label} exists."]})
    return err(422, "validation_failed", "Choose recipient.",
               {"recipient": [f"Choose which {label} receives this."]})


NAME_RESOURCES = ("suppliers", "cleaners", "customers",
                  "warehouses", "products", "pack-sizes")


def _normalise_name_payload(ep, data):
    """App sends {name, phone, location}; accept aliases, require a name,
    and return the existing record instead of duplicating a name that is
    already on the list. Returns (error_response, existing_obj)."""
    if ep["resource"] not in NAME_RESOURCES:
        return None, None
    for alias in ("full_name", "company_name", "customer_name",
                  "supplier_name", "cleaner_name",
                  "warehouse_name", "title"):
        if not data.get("name") and data.get(alias):
            data["name"] = data[alias]
    if not data.get("phone") and data.get("phone_number"):
        data["phone"] = data["phone_number"]
    if not data.get("location"):
        data["location"] = data.get("area") or data.get("address") or ""
        if not data["location"]:
            data.pop("location", None)
    name = str(data.get("name") or "").strip()
    if not name:
        return err(422, "validation_failed", "Enter the name.",
                   {"name": ["Enter the name."]}), None
    data["name"] = name
    if ep["resource"] == "warehouses":
        if not data.get("state") and data.get("location"):
            data["state"] = data["location"]
        Warehouse = apps.get_model("finished_store.Warehouse")
        existing = Warehouse.objects.filter(name__iexact=name).first()
        if existing is not None:
            if not existing.is_active:
                existing.is_active = True
                existing.save(update_fields=["is_active"])
            return None, existing
        return None, None
    phone = str(data.get("phone") or "").strip()
    for rec in ApiRecord.objects.filter(kind=ep["resource"])[:1000]:
        payload = rec.payload or {}
        if str(payload.get("name") or "").strip().lower() != name.lower():
            continue
        rec_phone = str(payload.get("phone") or "").strip()
        if not phone or not rec_phone or rec_phone == phone:
            return None, rec
    return None, None


def make_generic(ep, payload, user, role, parent_id=None, status="recorded"):
    ref = payload.get("reference") or f"{ep['resource'][:3].upper()}-{secrets.token_hex(6).upper()}"
    return ApiRecord.objects.create(kind=ep["resource"], reference=ref, status=status,
        parent_id=str(parent_id or ""), payload=payload, owner_id=user.pk, owner_role=role)



# ---- round-2 enforcement integration ---------------------------------------
PARENT_MODELS = {
    "cleaning-jobs": "bag_stock.CleaningJob", "corrections": "commerce.MoneyCorrectionRequest",
    "direct-sales": "sales.DirectSalePayment",  # G11 parent bug fix, "distributions": "sales.SalesDistributionRecord",
    "finished-handovers": "bag_stock.FinishedHandover", "handovers": "bag_stock.FinishedHandover",
    "money-handovers": "commerce.MoneyHandover", "production-handovers": "bag_stock.ProductionTransfer",
    "raw-receipts": "procurement.RawMaterialReceipt", "reported-sales": "commerce.ReportedSale",
    "sales-handovers": "bag_stock.SalesGoodsHandover", "warehouse-deliveries": "finished_store.WarehouseDelivery",
    "direct-sales-issues": "bag_stock.SalesGoodsHandover",
}
CREDIT_RESOURCES = {"direct-sales", "reported-sales", "distributions", "sales", "sales-results"}

def _customer_record(data):
    cid = data.get("customer_id") or data.get("customer")
    if cid and str(cid).isdigit():
        rec = ApiRecord.objects.filter(kind="customers", pk=cid).first()
        if rec: return rec
    name = str(data.get("buyer") or data.get("buyer_name") or data.get("customer_name") or "").strip()
    if name:
        for rec in ApiRecord.objects.filter(kind="customers")[:1000]:
            if str((rec.payload or {}).get("name") or "").strip().lower() == name.lower():
                return rec
    return None

def _credit_limit_for(data):
    # Sarah final 2026-12-30: the ONLY credit limit is the default
    # limit from Limits. A customer's own limit no longer exists:
    # any credit_limit on the customer record or in the sale payload
    # is ignored, never enforced.
    rec = ApiRecord.objects.filter(kind="credit-limits").order_by("-id").first()
    if rec:
        return (rec.payload or {}).get("default_limit")
    return None

def _server_outstanding(data):
    """Computed outstanding for the identified customer, or None."""
    rec = _customer_record(data)
    name = str((rec.payload or {}).get("name") if rec else
               data.get("buyer") or data.get("buyer_name") or "").strip()
    if not name:
        return None
    from .aggregates import customer_balances
    for c in customer_balances()["customers"]:
        if c["name"].lower() == name.lower():
            return c["outstanding_balance"]
    return "0.00"

def enforce_write(ep, data, user, role):
    """Raise E.ApiError on any rule breach. Called before every write."""
    res = ep["resource"]
    # Sarah final 2026-12-30: Limits keeps ONLY "Call an item late
    # after" (aged_days) and "Default credit limit" (default_limit).
    # MD approval above, cash proof above and a customer's own limit
    # are removed completely: old app builds may still send them;
    # they are stripped here, never stored and never enforced.
    if res == "credit-limits":
        for _k in list(data):
            if _k not in ("aged_days", "default_limit"):
                data.pop(_k, None)
    else:
        for _inert in ("md_approval_above", "cash_proof_above",
                       "credit_limit"):
            data.pop(_inert, None)
    # Stage 2: block over-balance + zero/negative quantities/prices.
    if ep["kind"] in ("create", "config_write"):
        from .stage2 import check_create
        check_create(ep, data, user, role)
    # money amount sanity where an amount is supplied on money/sale/expense writes
    if data.get("amount") is not None and res in ("money-handovers","direct-sales","reported-sales","expenses","payments","money"):
        E.validate_money_amount(data["amount"])
    if res == "expenses":
        # Tender aliases from the app form land in the tender field.
        if not data.get("tender"):
            data["tender"] = (data.get("payment_method")
                              or data.get("paid_from") or "")
        if data.get("paid_to") and not data.get("notes"):
            data["notes"] = data["paid_to"]
    if res == "expenses":
        # Photo evidence is optional at any amount (Sarah): never
        # required, never blocking. If one is provided it is kept;
        # a supplied attachment id must exist.
        att = data.get("attachment_id") or data.get("receipt_attachment_id")
        if att:
            data["attachment_id"] = att
            if len(str(att))==36 and not Attachment.objects.filter(pk=att).exists():
                raise E.ApiError(422,"proof_not_found","Receipt attachment not found.",{"attachment_id":["Not found."]})
    # partial caps when both quantities supplied
    sent = data.get("sent_qty", data.get("sent_packs", data.get("packs_sent")))
    recv = data.get("received_qty", data.get("received_packs"))
    if sent is not None and recv is not None:
        E.validate_partial(sent, recv, data.get("already_received", 0))
    # stock reservation
    if data.get("available_stock") is not None and data.get("requested_qty") is not None:
        E.check_stock_reservation(data["available_stock"], data["requested_qty"], data.get("already_reserved", 0))
    # Default credit limit on every credit sale path (SM + GM direct).
    # No cash-proof gate: large cash needs no proof attachment.
    credit_amt = data.get("credit_amount", data.get("amount_on_credit", data.get("balance") if res in CREDIT_RESOURCES else None))
    if credit_amt is None and str(data.get("payment_type","")).lower() == "credit":
        credit_amt = data.get("amount") or data.get("total_amount")
    if credit_amt is not None and (res in CREDIT_RESOURCES or data.get("payment_type")):
        _outstanding = _server_outstanding(data)
        if _outstanding is None:
            _outstanding = data.get("outstanding_balance", 0)
        result = E.check_credit_limit(_outstanding, credit_amt,
            _credit_limit_for(data), override=bool(data.get("credit_override")), actor_role=role)
        if result.get("override"):
            E.audit_override(actor_id=user.pk, actor_role=role,
                customer_id=data.get("customer_id") or data.get("customer"),
                outstanding=result["outstanding"], new_credit_amount=result["new_credit_amount"],
                limit=result["limit"], reason=data.get("override_reason",""))

def parent_obj(ep, pid):
    label = PARENT_MODELS.get(ep["resource"])
    if not label or pid is None or not str(pid).isdigit(): return None, None
    try: model = apps.get_model(label)
    except (LookupError, ValueError): return None, None
    return model, model.objects.filter(pk=pid).first()

def enforce_action(ep, data, user, role, pid, action):
    """Validate custody action against the real parent row; update its status.
    Returns parent obj or None. Raises E.ApiError."""
    model, obj = parent_obj(ep, pid)
    if model is not None and obj is None:
        raise E.ApiError(404, "not_found", "Record not found.")
    if obj is None:
        if ep["resource"] == "stock-adjustments":
            rec = ApiRecord.objects.filter(kind="stock-adjustments", pk=pid).first() if str(pid).isdigit() else None
            if rec is None: raise E.ApiError(404, "not_found", "Stock adjustment not found.")
            new_status = E.validate_transition(ep["resource"], rec.status, data.get("decision") or action)
            rec.status = new_status; rec.save(update_fields=["status","updated_at"]); return rec
        return None
    # version conflict
    if hasattr(obj, "version"):
        E.check_version(obj.version, data.get("version", data.get("if_match")))
    sender = getattr(obj, "sent_by_id", None) or getattr(obj, "sender_id", None) or getattr(obj, "recorded_by_id", None)
    receiver = getattr(obj, "recipient_id", None) or getattr(obj, "receiver_id", None)
    if action in ("accept","dispute","resolve","return","reject") and \
            ep["resource"] in ("production-handovers", "finished-handovers",
                               "sales-handovers", "direct-sales-issues",
                               "money-handovers"):
        # Missing recipient is a plain 422, never a silent pass.
        E.validate_sender_receiver(sender, receiver, user.pk, action)
    elif action in ("accept","dispute","verify","resolve","return","reject") and receiver:
        E.validate_sender_receiver(sender, receiver, user.pk, action)
    # Owner 2026-12-26: rejecting/returning a handover requires a reason;
    # the goods/money stay with the sender and the sender is notified.
    if action in ("return", "reject") and ep["resource"] in (
            "production-handovers", "finished-handovers", "sales-handovers",
            "direct-sales-issues", "money-handovers"):
        _reason = str(data.get("reason") or data.get("note") or
                      data.get("rejection_reason") or "").strip()
        if not _reason:
            raise E.ApiError(422, "reason_required",
                             "Write the reason for rejecting.",
                             {"reason": ["Reason is required."]})
    # partial receipt cap against real packs/bags
    sent_qty = getattr(obj, "packs", None) or getattr(obj, "bags", None) or getattr(obj, "quantity", None)
    recv = data.get("received_qty", data.get("received_packs", data.get("qty_received")))
    if recv is not None and sent_qty is not None:
        already = getattr(obj, "received_packs", 0) or 0
        outcome = E.validate_partial(sent_qty, recv, already)
        if hasattr(obj, "received_packs"):
            obj.received_packs = int(already) + int(float(recv))
    if action == "cost" and hasattr(obj, "cost_per_bag"):
        from decimal import Decimal as _Dec
        from django.utils import timezone as _tz
        _price = data.get("cost_per_bag", data.get("price_per_bag"))
        if _price in (None, ""):
            raise E.ApiError(422, "validation_failed",
                             "Enter the price per bag for this "
                             "procurement.",
                             {"cost_per_bag": ["Enter the price per bag."]})
        try:
            _price_d = _Dec(str(_price))
        except Exception:
            _price_d = None
        if _price_d is None or _price_d <= 0:
            raise E.ApiError(422, "validation_failed",
                             "Enter a price per bag above zero.",
                             {"cost_per_bag": ["Enter a price above zero."]})
        obj.cost_per_bag = _price_d
        # Total is always price x bags for THIS procurement; a
        # client total is never trusted over the MD price.
        obj.total_cost = (_price_d * _Dec(obj.num_bags or 0)).quantize(
            _Dec("0.01"))
        obj.cost_status = "approved"
        if hasattr(obj, "cost_approved_by_id"): obj.cost_approved_by_id = user.pk
        if hasattr(obj, "cost_approved_at"): obj.cost_approved_at = _tz.now()
        obj.save()
        return obj
    if hasattr(obj, "status") and action in ("accept","dispute","resolve","verify","return","reject","decision"):
        decision = data.get("decision")
        act = decision if action == "decision" and decision else action
        try:
            canonical = E.validate_transition(ep["resource"], obj.status, act)
            choices = {c[0] for c in obj._meta.get_field("status").choices or []}
            alias = {"received":"accepted","needs_review":"disputed","delivered":"accepted",
                     "partially_received":"partial","resolved":"resolved","returned":"returned"}
            if canonical == "returned" and "returned" not in choices \
                    and "rejected" in choices:
                alias["returned"] = "rejected"  # ProductionTransfer word
            if canonical == "received" and "received" in choices:
                alias["received"] = "received"  # SalesGoodsHandover word
            obj.status = canonical if not choices or canonical in choices else alias.get(canonical, canonical)
            # Stamp who decided, when, and why (receipt + MD daily report).
            from django.utils import timezone as _tz
            _reason = str(data.get("reason") or data.get("note") or
                          data.get("rejection_reason") or "").strip()
            if hasattr(obj, "decision_by_id"):
                obj.decision_by_id = user.pk
            if hasattr(obj, "decided_by_id"):
                obj.decided_by_id = user.pk
            if hasattr(obj, "decided_at"):
                obj.decided_at = _tz.now()
            if _reason and hasattr(obj, "reason"):
                obj.reason = _reason[:300]
            if _reason and hasattr(obj, "rejection_reason"):
                obj.rejection_reason = _reason[:300]
            if action in ("return", "reject"):
                if hasattr(obj, "returned_by_id"):
                    obj.returned_by_id = user.pk
                if hasattr(obj, "returned_at"):
                    obj.returned_at = _tz.now()
                # Unreceived finished packs stay with the sender.
                if hasattr(obj, "returned_packs") and hasattr(obj, "packs"):
                    obj.returned_packs = max(
                        0, obj.packs - (obj.received_packs or 0))
            if action == "accept" and hasattr(obj, "received_packs") \
                    and hasattr(obj, "packs") and recv is None:
                obj.received_packs = obj.packs
        except E.ApiError:
            # child-record actions (receipts/returns/flags) don't move parent status
            if action not in ("accept","dispute","verify","resolve","return","reject"):
                pass
            else:
                raise
        if obj.__class__.__name__ == "MoneyCorrectionRequest":
            from django.utils import timezone as _tz
            obj.decision_note = data.get("decision_note","") or data.get("note","")
            obj.decided_by_id = user.pk; obj.decided_at = _tz.now()
            obj.save(update_fields=["status","decision_note","decided_by","decided_at"])
        elif action == "cost" and hasattr(obj, "cost_per_bag"):
            for f in ("cost_per_bag","total_cost","cost_status"):
                if f in data: setattr(obj, f, data[f])
            obj.save()
        elif obj.__class__.__name__ == "MoneyHandover":
            # Model guard: only decision fields may change after send.
            obj.save(update_fields=["status", "reason", "decided_by",
                                    "decided_at"])
        else:
            obj.save()
    elif hasattr(obj, "received_packs") and recv is not None:
        obj.save(update_fields=["received_packs"])
    return obj

class _InternalRequest:
    def __init__(self, method, path, body, user, role):
        self.method=method; self.path=path; self.body=json.dumps(body or {}).encode()
        self.GET={}; self.FILES={}; self.content_type="application/json"
        self.headers={}; self._user=user; self._role=role

def dispatch_internal(method, path, body, user, role, idem_key=""):
    """Replay one queued action through the real endpoint handler."""
    import re as _re
    for ep in ENDPOINTS:
        if ep["method"] != method: continue
        pattern = "^" + _re.sub(r"\{(id|sale|stage|code|ref)\}", r"(?P<\1>[^/]+)", ep["path"]) + "$"
        m = _re.match(pattern, path)
        if not m: continue
        if ep["resource"] in ("auth", "factory-reset") or path.startswith("/api/v1/auth/"):
            return 403, {"code":"forbidden_role","message":"Auth actions cannot be replayed from sync.","fields":{}}
        if ep["roles"] and role not in ep["roles"] and not (
                method == "GET" and role == "md"):
            return 403, {"code":"forbidden_role","message":"Your role cannot use this endpoint.","fields":{}}
        req = _InternalRequest(method, path, body, user, role)
        try:
            resp = handle(req, ep, user, role, m.groupdict())
        except E.ApiError as e:
            return e.status, e.to_dict()
        try: payload = json.loads(resp.content or b"{}")
        except Exception: payload = {"data": resp.content.decode(errors="ignore")}
        return resp.status_code, payload
    return 404, {"code":"not_found","message":"Endpoint not found.","fields":{"path":[path]}}

def require_signing(data, user, role, request):
    """Owner 2026-12-27: PIN/thumbprint signing removed completely.

    Deliberate no-op, kept so call sites stay explicit: authenticated
    role checks are the only gate. Any legacy signing fields sent by
    an old app build are ignored, never verified, and no flow may
    require a PIN, slide or thumbprint signature.
    """
    return None

# ---- special handlers -------------------------------------------------------
def special(request, ep, user, role, params):
    path, method, data = ep["path"], ep["method"], body_of(request)
    if path == "/health/":
        try:
            with connection.cursor() as c: c.execute("SELECT 1")
            return ok({"status": "ok", "database": "ok"})
        except Exception:
            return err(503, "database_unavailable", "Database check failed.")
    if path == "/api/v1/factory-reset/":
        # Owner 2026-12-26: MD wipes the database for fresh records.
        # Only the MD account survives. Confirm text + password re-entry;
        # anything wrong deletes nothing.
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD can reset the factory database.")
        if data.get("confirm") != "RESET":
            return err(422, "confirm_required",
                       "Type RESET to confirm wiping the database.",
                       {"confirm": ["Type RESET exactly."]})
        if not A.check_user_password(user, data.get("password", "")):
            return err(422, "invalid_password", "Password is wrong.",
                       {"password": ["Wrong."]})
        from .factory_reset import factory_reset
        deleted = factory_reset(user)
        return ok({"status": "reset",
                   "message": ("Database wiped. Only your MD account "
                               "remains; record fresh from here."),
                   "deleted_total": sum(deleted.values()),
                   "deleted": deleted})
    if path == "/api/v1/schema/":
        from .openapi import build_schema
        return JsonResponse(build_schema())
    if path == "/api/v1/docs/":
        rows = "".join(f"<tr><td>{e['method']}</td><td>{e['path']}</td><td>{e['group']}</td></tr>" for e in ENDPOINTS)
        return HttpResponse(f"<!doctype html><title>Noor API docs</title><h1>Noor Foods API v1</h1>"
            f"<p>OpenAPI: <a href='/api/v1/schema/'>/api/v1/schema/</a> (import into Swagger/Postman).</p>"
            f"<table>{rows}</table>")
    if path == "/api/v1/md-phone/" or (
            path == "/api/v1/settings/" and method != "GET"):
        # Call MD (2026-12-30f): GET for any signed-in staff; the
        # MD alone sets his own number from Control. A body naming
        # another staff member is refused, never applied to them.
        from .md_phone import clean_phone, md_phone_payload
        if method == "GET":
            return ok(md_phone_payload())
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the Managing Director sets his own "
                       "phone number.")
        _target = data.get("staff_id") or data.get("user_id") \
            or data.get("id")
        if _target not in (None, "") and str(_target) != str(user.pk):
            return err(403, "forbidden_role",
                       "The Managing Director can only set his own "
                       "phone number.",
                       {"staff_id": ["Only your own number."]})
        _raw = next((data[k] for k in ("md_phone", "phone",
                                        "phone_number")
                     if k in data), None)
        if _raw is None:
            return err(422, "validation_failed",
                       "Enter the MD phone number.",
                       {"md_phone": ["Enter a phone number, or blank "
                                     "to clear it."]})
        _clean, _phone_err = clean_phone(_raw)
        if _phone_err:
            return err(422, "validation_failed", _phone_err,
                       {"md_phone": [_phone_err]})
        user.phone = _clean
        user.save(update_fields=["phone"])
        _config_changed(user, "api:md-phone", {"kind": "md-phone"})
        return ok(md_phone_payload())
    if path == "/api/v1/app/config/":
        _cfg = {"version": "1.2.0", "min_supported_version": "1.0.0",
                "business_name": "Noor-Am",
                "business_address": None, "business_phone": None,
                "feature_flags": {"offline_sync": True, "push": True},
                "roles": A.ROLES, "pack": {"size": "10kg", "pieces": 10}}
        if user is not None:  # MD phone is for signed-in staff only
            from .md_phone import md_phone_payload as _mdp
            _cfg.update(_mdp())
        return ok(_cfg)
    if path == "/api/v1/content/help/":
        from .md_phone import md_phone_payload as _mdp2
        _md_help = _mdp2() if user is not None else {
            "md_phone": None, "md_name": "", "md_phone_set": False,
            "md_tel": None}
        return ok({**_md_help, "topics": [
            {"title": "Call the MD", "body": (
                "Tap Call MD to phone the Managing Director."
                if _md_help["md_phone_set"] else
                "The Managing Director has not set his phone number "
                "yet. He sets it in Control.")},
            {"title": "Signing in", "body": "Use your username and password. Records submit directly. No PIN or thumbprint signing is needed for records."},
            {"title": "No activity", "body": "Press No activity today when there is no work, so the day is not left blank."},
            {"title": "Handovers", "body": "Goods and money stay with the sender until the receiver confirms. Confirm only what you really received; part receipts are fine."},
            {"title": "Shortage", "body": "If less arrives than was sent, tick the shortage box on goods handovers and write the reason. The missing quantity stays on record."},
            {"title": "Corrections", "body": "If a saved record is wrong, request a correction with the correct figure. The MD decides, then you edit and resubmit."},
            {"title": "Balances", "body": "Available is what you can use now. Pending is sent and waiting for the other person to confirm. Total is available plus pending, except cumulative money rows which say so."},
            {"title": "Receipts", "body": "Every saved record has a receipt with a QR code. Scan it to verify the record."},
            {"title": "Offline", "body": "Records saved without signal stay on the phone and send when signal returns. Check Waiting to send."},
        ]})
    if path == "/api/v1/auth/login/":
        u = A.find_user(data.get("username", ""))
        if not u or not A.check_user_password(u, data.get("password", "")):
            return err(401, "invalid_credentials", "Username or password is wrong.")
        if A.user_status(u) != "active":
            return err(403, "account_suspended", "This account cannot sign in.")
        # Unassigned pool staff can sign in; they hold no role yet.
        return ok(A.issue_tokens(u, data.get("device_id") or request.headers.get("X-Device-Id", "")))
    if path == "/api/v1/auth/refresh/":
        tokens, code = A.rotate_refresh(data.get("refresh", ""), data.get("device_id") or request.headers.get("X-Device-Id", ""))
        return ok(tokens) if tokens else err(401, code, "Refresh token is not valid.")
    if path == "/api/v1/auth/reset-requests/":
        PasswordResetRequest.objects.create(username=data.get("username", ""))
        _day = date.today().isoformat()
        _notify("security_alert", actor=None, sender=None, receiver=None,
                extra_roles=("md",),
                reference=f"api:reset_request:{data.get('username','')}:{_day}",
                dedupe_suffix=f"{data.get('username','')}:{_day}",
                payload={"action": "reset_request", "username": data.get("username", "")})
        return ok({"status": "waiting_for_md", "message": "Ask the MD to reset your password."}, 201)
    if path == "/api/v1/auth/logout/":
        A.revoke_all_refresh(user.pk)
        _deactivate_devices(user.pk)
        return ok({"status": "signed_out"})
    if path == "/api/v1/auth/me/":
        me = A.public_user(user)
        me["notifications_unread"] = _unread_count(user)
        me["unread_count"] = me["notifications_unread"]
        me["needs_action_count"] = _needs_action_count(user)
        return ok(me)
    if path == "/api/v1/auth/password/change/":
        # Force-shown after MD create/reset, but staff may keep the
        # MD-set password: {"action": "skip"} (or {"skip": true}) clears
        # the prompt without changing the password (owner decision).
        if data.get("action") == "skip" or data.get("skip") is True:
            if hasattr(user, "must_change_password"):
                user.must_change_password = False
                user.save(update_fields=["must_change_password"])
            return ok({"status": "password_kept", "must_change_password": False})
        if not A.check_user_password(user, data.get("current_password", "")):
            return err(422, "wrong_current_password", "Current password is wrong.", {"current_password": ["Wrong."]})
        if len(data.get("new_password", "")) < 10:
            return err(422, "weak_password", "New password needs at least 10 characters.", {"new_password": ["Too short."]})
        user.set_password(data["new_password"])
        if hasattr(user, "must_change_password"): user.must_change_password = False
        user.save()
        A.revoke_all_refresh(user.pk)
        return ok({"status": "password_changed", "locked": True})
    if path == "/api/v1/sync/":
        items = data.get("items", [])
        if not isinstance(items, list):
            return err(422, "validation_failed", "items must be a list.", {"items":["Must be a list."]})
        results = replay_sync_batch(user, role, items,
            lambda method, p, b, key: dispatch_internal(method, p, b, user, role, key))
        _acc = sum(1 for r in results if r.get("status") in ("accepted", "duplicate"))
        _bad = len(results) - _acc
        _code = 201 if not _bad else 422 if not _acc else 207
        return ok({"results": results, "accepted": _acc, "errors": _bad,
                   "has_errors": bool(_bad)}, _code)
    if path in ("/api/v1/auth/signing/challenge/",
                "/api/v1/auth/signing/verify/",
                "/api/v1/auth/signing/register-key/",
                "/api/v1/auth/pin/set/", "/api/v1/auth/pin/verify/",
                "/api/v1/auth/pin/reset/",
                "/api/v1/auth/password/reentry/"):
        # Signing removed (owner 2026-12-27): legacy endpoints are
        # fenced with 410 Gone so old app builds stop calling them.
        # Standard error shape {code, message, fields, request_id};
        # records themselves submit directly with no signing step.
        return err(S.GONE_STATUS, S.GONE_CODE, S.GONE_MESSAGE)
    if path == "/api/v1/commissions/statement/":
        # Retained-at-sale (owner 2026-12-25): no statement to approve or
        # pay. This returns what the seller retained and what expected
        # company money they hold / sent to the GM.
        from .target_rewards import retained_summary
        q = request.GET
        sm_id = q.get("sm_id") or q.get("sales_manager_id") or user.pk
        if role == "sales_manager" and str(sm_id) != str(user.pk):
            return err(403, "forbidden_role",
                       "You can only see your own commission.")
        try:
            return ok(retained_summary(sm_id, q.get("period_start"),
                                       q.get("period_end")))
        except (KeyError, ValueError, TypeError) as e:
            return err(422, "validation_failed", _plain_error(e))
    return err(404, "not_found", "Not found.")


def aggregate(request, ep, user, role, params):
    model = bound_model(ep)
    data = {"resource": ep["path"], "role": role}
    _month_q = request.GET.get("month")
    if _month_q:
        from .month_scope import is_valid as _mv
        if not _mv(_month_q):
            return err(422, "validation_failed",
                       "Choose a valid month (YYYY-MM).",
                       {"month": ["Use YYYY-MM."]})
    # v2 computed figures (G3); count/latest below stay for compatibility.
    try:
        from . import aggregates as _AG
        _path = ep["path"]
        if _path == "/api/v1/home/":
            # Batched home (2026-12-29d 7): dashboard + custody +
            # needs-action + notification counts in one response.
            from .corrections_20261229d import home_payload
            _home = home_payload(user, role,
                                 month=request.GET.get("month"))
            data.update(_home)
            data["figures"] = _home["figures"]
            return ok(data)
        elif _path == "/api/v1/oversight/who-holds-what/":
            # Pending/open + recent history (2026-12-29d 4).
            try:
                _hist_limit = int(request.GET.get("history_limit")
                                  or request.GET.get("limit") or 100)
            except (TypeError, ValueError):
                _hist_limit = 100
            _who_payload = _AG.who_holds_payload(_hist_limit, month=request.GET.get("month"))
            data.update(_who_payload)
            data["pending_handovers"] = _who_payload["pending"]
            data["count"] = _who_payload["pending_count"]
            return ok(data)
        elif ep["resource"] == "dashboards":
            _month = request.GET.get("month")
            data["figures"] = _AG.dashboard_figures(
                role, user, month=_month)
            if _month:
                from .changes_20261230 import (month_summary as _ms,
                                               month_options as _mo)
                data["month"] = _month
                data["month_options"] = _mo()
                data["month_summary"] = _ms(_month)
                if isinstance(data["figures"], dict):
                    data["figures"]["month_summary"] = \
                        data["month_summary"]
            # Cards + flattened MD figures at top level too (1/6).
            if isinstance(data["figures"], dict):
                for _k in ("cards", "md_totals", "owed_to_company",
                           "sales_by_channel", "raw_bags", "clean_bags",
                           "raw_clean_bags", "production_bags",
                           "finished_packs", "sales_manager_packs",
                           "company_packs", "sales_week_packs",
                           "sales_week_amount", "sales_today_packs",
                           "sales_today_amount", "owed_total",
                           "with_sales_managers", "with_warehouses",
                           "warehouse_outstanding",
                           "with_general_manager",
                           "gm_not_yet_sent_to_md", "bran_not_yet_sent_to_md",
                           "gm_to_md_pending",
                           "customer_owed_total", "raw_clean_maize",
                           "raw_clean_wheat", "raw_clean_available",
                           "raw_clean_pending", "finished_maize",
                           "finished_wheat", "finished_available",
                           "finished_pending", "sales_manager_maize",
                           "sales_manager_wheat",
                           "sales_manager_available",
                           "sales_manager_pending", "company_maize",
                           "company_wheat", "company_available",
                           "company_pending", "month_basis"):
                    if _k in data["figures"]:
                        data[_k] = data["figures"][_k]
        elif _path.startswith("/api/v1/stock/"):
            data["balances"] = _AG.stock_balances(
                role, user, _path, month=request.GET.get("month"))
            data["figures"] = data["balances"]
            data["month"] = data["balances"].get("month")
            data["month_basis"] = data["balances"].get("month_basis")
        elif _path == "/api/v1/money/summary/":
            data["figures"] = _AG.money_summary(
                role, user, month=request.GET.get("month"))
            if isinstance(data["figures"], dict):
                for _k in ("month", "month_basis", "owed_to_company",
                           "with_sales_managers", "with_warehouses",
                           "warehouse_outstanding",
                           "with_general_manager",
                           "gm_not_yet_sent_to_md", "bran_not_yet_sent_to_md",
                           "gm_to_md_pending",
                           "with_customers", "owed_total",
                           "owed_to_company_total",
                           "customer_owed_total"):
                    if _k in data["figures"]:
                        data[_k] = data["figures"][_k]
        elif _path.startswith("/api/v1/money/trace/"):
            data["figures"] = _AG.money_trace(params.get("sale") or params.get("id"))
        elif _path == "/api/v1/oversight/aged/":
            data["figures"] = _AG.aged_handovers(role, user)
        elif _path.startswith("/api/v1/oversight/custodians/"):
            _cid = params.get("id")
            if _cid in (None, ""):
                _custodians = _AG.custodians_payload(month=request.GET.get("month"))
                _who_payload = _AG.who_holds_payload(month=request.GET.get("month"))
                _who = _who_payload["pending"]
                data["figures"] = {"custodians": _custodians,
                                   **_who_payload}
                data["custodians"] = _custodians
                data.update(_who_payload)
                data["pending_handovers"] = _who_payload["pending"]
            else:
                _fig = _AG.custodian_figures(_cid, month=request.GET.get("month"))
                _staff = _user_by_id(_cid)
                _history = []
                if _staff is not None:
                    from .custody import custody_history
                    _history = custody_history(_staff)
                    _mth = request.GET.get("month")
                    if _mth:
                        _history = [h for h in _history
                                    if str(h.get("date") or "")[:7]
                                    == _mth]
                _fig = {**_fig, "staff": _fig, "history": _history}
                data["figures"] = _fig
                data.update({k: _fig.get(k) for k in (
                    "name", "full_name", "staff_name", "initials",
                    "role", "role_title", "holdings", "balances",
                    "totals", "history")})
        elif _path == "/api/v1/decisions/":
            data["figures"] = _AG.decisions_queue(role, user)
        elif _path in ("/api/v1/oversight/", "/api/v1/settings/"):
            data["figures"] = _AG.oversight_counts(role, user)
            if _path == "/api/v1/settings/":
                from .md_phone import md_phone_payload as _mdp3
                data.update(_mdp3())
                data["figures"].update(_mdp3())
            if role in ("md", "gm"):
                _custodians = _AG.custodians_payload(month=request.GET.get("month"))
                _who_payload = _AG.who_holds_payload(month=request.GET.get("month"))
                data["figures"].update({
                    "custodians": _custodians,
                    **_who_payload,
                    "owed_to_company": _AG.owed_to_company(
                        month=request.GET.get("month")),
                    "sales_by_channel": _AG.sales_channel_totals()})
                data["custodians"] = _custodians
                data.update(_who_payload)
                data["pending_handovers"] = _who_payload["pending"]
        elif _path == "/api/v1/customers/balances/":
            data["figures"] = _AG.customer_balances(role, user)
            data["balances"] = data["figures"]["customers"]
        elif _path.startswith("/api/v1/customers/") and _path.endswith("/balance/"):
            _bal = _AG.customer_balances(role, user)
            _cid = str(params.get("id") or "")
            _cust = next((c for c in _bal["customers"]
                          if str(c["customer_id"]) == _cid), None)
            data["figures"] = {"customer": _cust,
                **({"total_outstanding": _bal["total_outstanding"]}
                   if "total_outstanding" in _bal else {}),
                "basis": _bal["basis"]}
            if _cust:
                # Flattened for detail screens (same figures).
                data.update(_cust)
                data["figures"].update(_cust)
        elif ep["resource"] == "handovers-incoming":
            data["figures"] = _AG.incoming_handovers(user)
            _needs = _AG.needs_action_rows(user, role)
            data["figures"]["needs_action"] = _needs
            data["figures"]["needs_action_count"] = len(_needs)
            data["figures"]["unread_count"] = _unread_count(user)
            data.update(data["figures"])
        elif _path.startswith("/api/v1/reports/"):
            _params = dict(params or {})
            _params.update({k: v for k, v in request.GET.items()})
            data["figures"] = _AG.report_figures(_path, user, role, _params)
            if isinstance(data["figures"], dict):
                for _k in ("month", "period", "period_start",
                           "period_end"):
                    if _k in data["figures"]:
                        data[_k] = data["figures"][_k]
        elif _path.startswith("/api/v1/team-members/"):
            data["figures"] = _AG.team_ledger(params.get("id"))
        elif _path == "/api/v1/targets/mine/":
            _T = apps.get_model("pricing.SalesTarget")
            from .target_rewards import target_out
            data["figures"] = {"targets": [target_out(o, role) for o in
                                _T.objects.filter(sales_manager_id=user.pk).order_by("-id")[:20]]}
        elif _path.endswith("/thread/"):
            _Note = apps.get_model("bag_stock.FinishedReviewNote")
            _hid = params.get("id")
            _notes = _Note.objects.filter(handover_id=_hid).order_by("id")[:200] \
                if str(_hid).isdigit() else []
            data["messages"] = [serialize(o, role, user=user) for o in _notes]
            data["figures"] = {"message_count": len(data["messages"])}
        elif ep["resource"] == "bran":
            from .balances import bran_balances as _bb
            from .month_scope import is_past_month as _ipm, \
                month_location_rows as _mlr
            _bmonth = request.GET.get("month")
            if _ipm(_bmonth):
                _rows = [r for r in _mlr(_bmonth)
                         if r["key"] == "bran_bags"]
            else:
                _rows = list(_bb().values())
            data["figures"] = {
                "stock": _AG.stock_balances(role, user).get("bran", {}),
                "balances": _rows,
                "bran_balance": {r["material"]: r["total"] for r in _rows},
                "bran_in_store": sum(r["total"] for r in _rows),
                "bran_available": sum(r["available"] for r in _rows),
                "bran_pending": sum(r["pending"] for r in _rows),
                "stock_by_location": _AG.stock_balances(
                    role, user).get("stock_by_location", [])}
            data["balances"] = _rows
        elif ep["resource"] == "ledger":
            _movements = _AG.ledger_movements(user, role)
            data["figures"] = {"stock": _AG.stock_balances(role, user),
                               "movements": _movements}
            data["movements"] = _movements
            data["latest"] = _movements
    except Exception:
        _log.exception("computed aggregate failed for %s", ep["path"])
    if ep["resource"] == "dashboards":
        _rec_qs = ApiRecord.objects.all()
        if role not in ("md", "gm"):
            _rec_qs = _rec_qs.filter(owner_id=user.pk)
        waiting = _rec_qs.filter(status__in=("pending","needs_review","partially_received")).count()
        data.update({"custody_summary": {"records": _rec_qs.count()},
                     "actions_waiting": waiting,
                     "quick_counts": {"notifications_unread": _unread_count(user),
                                  "unread_count": _unread_count(user),
                                  "needs_action_count": _needs_action_count(user)},
                     "daily_record_status": "recorded" if ApiRecord.objects.filter(kind="daily-records", owner_id=user.pk).exists() else "unknown"})
    if ep["resource"] == "ledger":
        data["count"] = len(data.get("movements") or [])
    elif model is not None:
        try:
            qs = filtered_qs(request, model)
            if ep["path"] == "/api/v1/targets/mine/" and role == "sales_manager":
                qs = model.objects.filter(sales_manager_id=user.pk).order_by("-pk")[:500]
            if ep["path"].endswith("/thread/") and str(params.get("id") or "").isdigit():
                qs = model.objects.filter(pk=params["id"])
            if role not in ("md", "gm"):
                _fields = {f.name for f in model._meta.concrete_fields}
                for _f in ("recorded_by", "sent_by", "sender", "officer",
                            "issued_by", "received_by", "requested_by",
                            "sales_manager", "owner"):
                    if _f in _fields:
                        qs = [o for o in qs
                              if getattr(o, _f + "_id", None) == user.pk
                              or getattr(o, "recipient_id", None) == user.pk]
                        break
            data["count"] = qs.count()
            data["latest"] = [serialize(o, role, user=user) for o in qs[:10]]
        except Exception:
            data["count"] = 0; data["latest"] = []
    else:
        qs = generic_qs(ep, user, role)
        data["count"] = qs.count()
        data["latest"] = [serialize(o, role, user=user) for o in qs[:10]]
    if params: data["params"] = params
    return ok(data)


# ---- audit: every important API action -----------------------------------
# Stage 3: the API path previously wrote almost no AuditLog rows (a full
# day of actions left 1 row). One central hook in dispatch() now records
# every successful mutation (create/accept/reject/correction/price/staff/
# expense decision/...) plus refused sensitive attempts. No request body,
# password, token or amount is stored: resource, action, object id, status.
_AUDIT_SKIP_RESOURCES = {"notifications", "factory-reset",
                         "opening-balances"}  # own audit rows already
_AUDIT_SENSITIVE = {"staff", "prices", "commissions", "targets",
                    "thresholds", "cost-rates", "expenses",
                    "factory-reset", "opening-balances", "settings",
                    "credit-limits", "exports", "audit"}

def _audit_api(request, ep, user, role, params, response):
    _act = getattr(request, "_act_as", None)
    if _act and request.method != "GET":
        # Audit shows the MD as actor, with acted role/on-behalf in
        # the description added by the custody audit row; keep the
        # staff identity here for record linkage but never lose MD.
        pass
    try:
        method = request.method
        if method == "GET":
            return  # view-as writes its own audit row in custody handler
        resource = ep.get("resource") or "api"
        path = ep.get("path") or request.path
        if resource in _AUDIT_SKIP_RESOURCES:
            return
        if path in ("/api/v1/auth/refresh/",):
            return
        status = getattr(response, "status_code", 0)
        if status >= 400 and resource not in _AUDIT_SENSITIVE:
            return
        # Resolve actor: login is public, user comes from the response.
        actor = user
        data = {}
        try:
            data = json.loads(response.content or b"{}")
        except Exception:
            data = {}
        inner = data.get("data") if isinstance(data, dict) else None
        if actor is None and isinstance(inner, dict):
            uid = inner.get("id") or (inner.get("user") or {}).get("id") \
                if isinstance(inner.get("user"), dict) else inner.get("id")
            actor = _user_by_id(uid)
        segments = [s for s in path.split("/") if s and not s.startswith("{")]
        tail = segments[-1] if segments else resource
        if ep.get("kind") == "create" or tail == resource:
            action = {"POST": "create", "PUT": "update",
                      "PATCH": "update", "DELETE": "delete"}.get(method, method.lower())
        else:
            action = tail.replace("-", "_")
        if status >= 400:
            action = f"{action}_refused"
        object_id = str((params or {}).get("id") or
                        (inner.get("id") if isinstance(inner, dict) else "")
                        or "")
        from audit.models import AuditLog
        from django.db import transaction as _tx
        with _tx.atomic():
            AuditLog.objects.create(
                user_id=getattr(actor, "pk", None),
                user_name=(getattr(actor, "full_name", "") or
                           getattr(actor, "username", "") or "")[:200],
                user_role=(role or getattr(actor, "role", "") or "")[:50],
                module=resource[:100], action=action[:100],
                object_type=(ep.get("model") or resource)[:100],
                object_id=object_id[:50],
                description=f"{method} {path} -> {status}"[:500],
                ip_address=request.META.get("REMOTE_ADDR"))
    except Exception:
        _log.exception("audit log write failed")

@csrf_exempt
def dispatch(request, ep, **params):
    method = request.method
    # Machines list/name-adding removed (owner 2026-12-27): milling has
    # no machine field. Plain 410, nothing created or listed.
    if ep.get("resource") == "machines" or \
            ep["path"].startswith("/api/v1/machines"):
        return err(410, "machines_removed",
                   "Machines are no longer used. Milling has no machine field.")
    # Signing/PIN removed (owner 2026-12-27): legacy endpoints are
    # fenced 410 Gone for every caller, like machines above. Records
    # submit directly after the normal role check; thumbprint unlock
    # is login-only on the device and is never required here.
    if ep["path"].startswith(("/api/v1/auth/signing/", "/api/v1/auth/pin/")) \
            or ep["path"] == "/api/v1/auth/password/reentry/":
        return err(S.GONE_STATUS, S.GONE_CODE, S.GONE_MESSAGE)
    if method != ep["method"]:
        return err(405, "method_not_allowed", f"Use {ep['method']}.")
    user = role = None
    if ep["public"] and request.headers.get("Authorization"):
        # Optional auth on public endpoints (receipt lookup): a signed-in
        # staff member gets the full record, the public gets safe fields.
        _u, _r, _code = A.authenticate(request)
        if not _code:
            user, role = _u, _r
    if not ep["public"]:
        user, role, code = A.authenticate(request)
        if code:
            return err(401 if code != "account_suspended" else 403, code,
                       "Sign in required." if code == "authentication_required" else "Token or account is not valid.")
    # --- MD act-as staff (Sarah 2026-12-30 item 2, replaces the
    # 2026-12-29d view-only rule) ---
    # ?view_as=<staff_id> (aliases view_as_id/as_staff_id/staff_id in
    # the query, X-View-As-Staff-Id header, or view_as in a body):
    # MD only. Reads are scoped exactly as the staff member; the MD
    # may also perform that role's duties. Balances/workflow belong
    # to the staff role (identity swapped for handling), while an
    # ActAsAttribution row + audit show the MD as recorder with the
    # role he acted in. MD-only areas (staff, audit, settings,
    # prices, factory reset, devices, auth) stay fenced while
    # acting, and acting as another MD is refused.
    from .corrections_20261229d import view_as_raw as _view_as_raw
    # JSON body only: reading a multipart upload stream here would
    # break the attachment upload itself.
    _va_body = body_of(request) if (
        request.content_type
        and "application/json" in request.content_type) else None
    _va_raw = _view_as_raw(request, _va_body)
    _view_as = None
    _actor = None
    if _va_raw is not None:
        if user is None:
            return err(401, "authentication_required",
                       "Sign in required.")
        if "md" not in A.roles_of(user):
            return err(403, "view_as_forbidden",
                       "Only the Managing Director can view as "
                       "another staff member.")
        if ep["resource"] in ("devices", "factory-reset", "auth",
                              "staff", "audit", "settings", "exports",
                              "md-phone",
                              "staff-view-as", "notifications") and \
                method != "GET":
            return err(403, "act_as_forbidden",
                       "This cannot be done while acting as "
                       "another staff member. Exit act-as first.")
        if not str(_va_raw).isdigit():
            return err(422, "validation_failed",
                       "Choose the staff member to view as.",
                       {"view_as": ["Staff id must be a number."]})
        _target = A.user_model().objects.filter(
            pk=int(_va_raw)).first()
        if _target is None:
            return err(404, "not_found", "Staff member not found.")
        _target_role = A.role_of(_target)
        if not _target_role:
            return err(422, "view_as_no_role",
                       "That staff member has no role to act in.")
        if _target_role == "md" or _target.pk == user.pk:
            return err(403, "act_as_forbidden",
                       "The Managing Director cannot act as "
                       "another Managing Director.")
        _actor = user
        _view_as = {"actor_id": user.pk,
                    "actor_name": getattr(user, "full_name", "")
                    or getattr(user, "username", ""),
                    "target_id": _target.pk,
                    "target_role": _target_role,
                    "staff_id": _target.pk,
                    "staff_name": getattr(_target, "full_name", "")
                    or getattr(_target, "username", ""),
                    "role": _target_role, "read_only": False,
                    "act_as": True, "acted_role": _target_role}
        request._view_as = _view_as
        request._act_as = _view_as
        user, role = _target, _target_role
    if not ep["public"]:
        # A permanent holder covering another role may use both roles'
        # endpoints; act in the role this endpoint belongs to.
        _roles = A.roles_of(user)
        # Covering dashboard entry: ?acting_role=<covered role> (or
        # X-Acting-Role header) selects that role for home/dashboard
        # and duties, when the user really holds/covers it.
        _acting = (request.GET.get("acting_role")
                   or request.GET.get("cover_role")
                   or request.headers.get("X-Acting-Role", ""))
        if not _acting and method != "GET":
            # Duties from the covered dashboard may carry the
            # acting role in the body instead of the header.
            try:
                _peek = json.loads(request.body or b"{}")
            except Exception:
                _peek = {}
            if isinstance(_peek, dict):
                _acting = (_peek.get("acting_role")
                           or _peek.get("cover_role")
                           or _peek.get("covered_role") or "")
                # A GM-source money send (direct / manager / bran
                # to MD) can only be the GM: a holder covering a
                # vacant GM sends as GM, not as their own role.
                if (not _acting and "gm" in _roles
                        and ep["resource"] == "money-handovers"
                        and str(_peek.get("source") or "").lower()
                        in ("direct_sales", "sales_manager_money",
                            "bran_money", "bran", "direct")):
                    _acting = "gm"
        if _acting and _acting in _roles:
            role = _acting
        if ep["roles"] and role not in ep["roles"]:
            _match = [r for r in _roles if r in ep["roles"]]
            if _match:
                role = _match[0]
        # role gate: writes strict; reads also allow md/gm oversight (MD cannot submit operational records)
        allowed = ep["roles"]
        if ep["path"] in ("/api/v1/roles/cover/me/", "/api/v1/cover/me/",
                          "/api/v1/cover-context/", "/api/v1/auth/me/"):
            allowed = []  # any signed-in staff, incl. unassigned
        if _view_as and ep["resource"] in ("dashboards", "home"):
            allowed = []  # target-role figures, whatever dashboard path
        if allowed and role not in allowed:
            # Oversight reads: MD/GM may GET operational records, but MD-only
            # areas (staff, audit, decisions, settings, exports, view-as,
            # another staff member's custody, money trace) never open to GM.
            # Writes are role-strict for everyone: MD never submits
            # operational records, staff never perform MD tasks.
            md_only_read = ep["resource"] in (
                "staff", "audit", "decisions", "settings", "exports",
                "staff-view-as", "staff-inventories", "oversight", "money",
                "commissions",
                "cost-rates", "targets", "thresholds",
                "financial-performance", "warehouse-accounts",
                "expenses",
                "warehouse-payments") or \
                ep["path"].startswith("/api/v1/custody/staff/")
            oversight = method == "GET" and (
                "md" in _roles or ("gm" in _roles and not md_only_read))
            if not oversight:
                _audit_api(request, ep, user, role, params,
                           err(403, "forbidden_role", "refused"))
                return err(403, "forbidden_role", "Your role cannot use this endpoint.")
    # Legacy X-Signature-Method header ignored (signing removed).
    # Malformed / non-object JSON is refused after auth + role checks
    # (401/403 keep precedence) and before idempotency, so a garbage
    # body can neither perform an action nor poison a replay key.
    if _malformed_json_body(request):
        return err(422, "validation_failed",
                   "Request body must be a JSON object.",
                   {"body": ["Send a JSON object."]})

    # idempotency replay (writes). Stage 2 double-tap guard: an
    # identical POST create from the same user to the same endpoint
    # within 10 seconds returns the first response, not a duplicate.
    # A client Idempotency-Key always wins when sent.
    idem_key = request.headers.get("Idempotency-Key", "")
    _auto_key = ""
    if not idem_key and method == "POST" and user is not None \
            and ep["kind"] in ("create", "action") \
            and ep["resource"] not in ("auth", "factory-reset",
                                       "notifications", "staff"):
        _auto_key = "auto:" + hashlib.sha256(
            (request.body or b"")).hexdigest()
        from django.utils import timezone as _tz3
        from datetime import timedelta as _td3
        _prev_auto = IdempotencyRecord.objects.filter(
            user_id=user.pk, key=_auto_key, method=method,
            path=request.path,
            created_at__gte=_tz3.now() - _td3(seconds=10)).first()
        if _prev_auto is not None and _prev_auto.status_code == 201:
            return JsonResponse(_prev_auto.response,
                                status=_prev_auto.status_code)
    body_hash = hashlib.sha256(request.body or b"").hexdigest()
    if idem_key and method in ("POST", "PUT", "PATCH") and user is not None:
        prev = IdempotencyRecord.objects.filter(user_id=user.pk, key=idem_key, method=method, path=request.path).first()
        if prev and prev.status_code >= 400:
            # A failed attempt must never poison retries (queued MD
            # decisions hung on a stored error). Re-dispatch it.
            prev.delete(); prev = None
        if prev:
            # Keep-mine resolution may add resolution fields to the
            # same queued item; that is the same request, not a conflict.
            if prev.body_hash != body_hash:
                try:
                    _new_body = json.loads(request.body or b"{}")
                except Exception:
                    _new_body = {}
                if not (isinstance(_new_body, dict) and
                        (_new_body.get("resolution") == "keep_mine" or
                         _new_body.get("keep_mine") or
                         _new_body.get("force_resolution"))):
                    return err(409, "idempotency_conflict", "Idempotency-Key was used with a different body.")
                prev.delete(); prev = None
            if prev is not None:
                return JsonResponse(prev.response, status=prev.status_code)

    from . import corrections_20261229d as _D
    response = None
    if method == "GET":
        # Short-TTL dashboard/home/oversight cache (per user/role/
        # view-as target; cleared by any successful write).
        response = _D.cached_dashboard_response(
            request, user, role,
            _view_as["target_id"] if _view_as else None)
    if response is None:
        try:
            if method == "GET":
                # Per-request memo scope: repeated role/user/price/
                # aggregate lookups in one read happen once. Writes
                # never run in a scope, so nothing goes stale.
                from .request_cache import request_scope
                with request_scope(view_as=_view_as):
                    response = handle(request, ep, user, role, params)
            else:
                response = handle(request, ep, user, role, params)
        except S.SigningError as e:
            _audit_api(request, ep, user, role, params,
                       err(e.status, e.code, e.message, e.fields))
            return err(e.status, e.code, e.message, e.fields)
        if _view_as and response.status_code in (200, 201) and \
                "application/json" in (response.get("Content-Type")
                                       or ""):
            _rec_id = ""
            try:
                _body = json.loads(response.content or b"{}")
                if isinstance(_body, dict):
                    _data = _body.get("data")
                    if isinstance(_data, dict):
                        _rec_id = _data.get("id") or ""
                    _body["view_as"] = _view_as
                    _body["act_as"] = _view_as
                    if isinstance(_data, dict):
                        _data["view_as"] = _view_as
                        _data["act_as"] = _view_as
                        _data["read_only"] = False
                        if method != "GET":
                            _data["recorded_by"] = _view_as["actor_name"]
                            _data["recorded_by_name"] = \
                                _view_as["actor_name"]
                            _data["acted_role"] = _view_as["acted_role"]
                            _data["on_behalf_of"] = _view_as["staff_name"]
                    response = JsonResponse(
                        _body, status=response.status_code)
            except Exception:
                pass
            try:
                from .custody import _audit as _va_audit
                _va_audit(_actor, user,
                          "act_as" if method != "GET" else "view_as")
            except Exception:
                pass
            if method != "GET":
                try:
                    from .changes_20261230 import record_act_as
                    record_act_as(ep["resource"], _rec_id,
                                  ep["path"], _actor, user,
                                  _view_as["acted_role"])
                except Exception:
                    pass
        _D.store_dashboard_response(
            request, user, role,
            _view_as["target_id"] if _view_as else None, response)
    # Cover attribution: duty in covered role recorded under covering
    # staff, covered role + holder named; response carries cover data.
    if not _view_as and user is not None and response.status_code in (200, 201):
        try:
            from .role_management import cover_context as _cover_ctx
            _cover = _cover_ctx(user)
        except Exception:
            _cover = None
        if _cover and (role == _cover["covering_role"]
                       or ep["resource"] in ("home", "dashboards")):
            _rid = ""
            try:
                _b = json.loads(response.content or b"{}")
                _d = _b.get("data") if isinstance(_b, dict) else None
                if isinstance(_d, dict):
                    _rid = str(_d.get("id") or "")
            except Exception:
                pass
            if method != "GET":
                try:
                    from .models import ActAsAttribution as _Attr
                    _Attr.objects.create(
                        actor_id=user.pk,
                        actor_name=getattr(user, "full_name", "") or "",
                        # Vacant role: no holder (0), recorder +
                        # covered role still named.
                        target_id=_cover["for_user_id"] or 0,
                        target_name=_cover["for_user_name"],
                        acted_role=_cover["covering_role"],
                        action=f"cover:{method} {request.path}",
                        resource=ep.get("resource", ""), record_id=_rid)
                    from django.apps import apps as _apps
                    _AL = _apps.get_model("audit.AuditLog")
                    _AL.objects.create(
                        user_id=user.pk,
                        user_name=getattr(user, "full_name", "") or "",
                        user_role=_cover["covering_role"], module="api_v1",
                        action="cover_duty",
                        object_type="api_v1.RoleAssignment",
                        object_id=str(_cover["assignment_id"]),
                        description=(
                            f"{getattr(user, 'full_name', '')} covering "
                            f"{_cover['covering_role_title']} for "
                            f"{_cover['for_user_name']}: "
                            f"{method} {request.path}"))
                except Exception:
                    pass
            if "application/json" in (response.get("Content-Type") or ""):
                try:
                    _body = json.loads(response.content or b"{}")
                    if isinstance(_body, dict):
                        _body["cover"] = _cover
                        _body["cover_context"] = _cover
                        _data = _body.get("data")
                        if isinstance(_data, dict):
                            _data.setdefault("cover", _cover)
                            _data.setdefault("cover_context", _cover)
                            if method != "GET":
                                _data["covering_staff_name"] = _cover["covering_staff_name"]
                                _data["recorded_by_name"] = _cover["covering_staff_name"]
                                _data["acted_role"] = _cover["covering_role"]
                                _data["covered_role"] = _cover["covering_role"]
                                _data["covered_role_title"] = _cover["covering_role_title"]
                                _data["on_behalf_of"] = _cover["for_user_name"]
                        response = JsonResponse(_body, status=response.status_code)
                except Exception:
                    pass
    _audit_api(request, ep, user, role, params, response)
    if method != "GET" and 200 <= response.status_code < 300:
        _D.invalidate_dashboard_cache()

    if _auto_key and response.status_code == 201:
        try:
            IdempotencyRecord.objects.update_or_create(
                user_id=user.pk, key=_auto_key, method=method,
                path=request.path,
                defaults={"body_hash": body_hash,
                          "status_code": response.status_code,
                          "response": json.loads(
                              response.content or b"{}")})
            # refresh the 10s window from this response
            IdempotencyRecord.objects.filter(
                user_id=user.pk, key=_auto_key, method=method,
                path=request.path).update(
                created_at=__import__("django.utils.timezone",
                                      fromlist=["now"]).now())
        except IntegrityError:
            pass
    if idem_key and method in ("POST", "PUT", "PATCH") and user is not None and 200 <= response.status_code < 300 and ep["resource"] != "factory-reset":
        try:
            IdempotencyRecord.objects.create(user_id=user.pk, key=idem_key, method=method,
                path=request.path, body_hash=body_hash, status_code=response.status_code,
                response=json.loads(response.content or b"{}"))
        except IntegrityError:
            pass
    from .corrections_20261229d import apply_etag
    return apply_etag(request, response)


def _direct_sale_price(material, size_label, on):
    """MD-set company/direct price; None when the MD has not set one.

    Robust to stored/client spellings (channel direct/gm/company,
    material case, size '10 kg'/'10.0') via PriceConfig normalisation,
    and to a price whose start date is still in the future: the app
    shows that price as locked from prices/, so saving must find the
    same price instead of claiming the MD set none."""
    PriceConfig = apps.get_model("pricing.PriceConfig")
    return PriceConfig.get_active_price(
        "company", material, size_label, on)


def _normalise_price(data):
    """Price create (MD): store the canonical row whatever spelling
    the client sent, so prices/ display and direct-sale lookup agree.
    Accepts channel aliases (direct/gm/company direct/sales manager),
    material/material_type, size variants, price aliases and
    effective-date aliases. Idempotent."""
    from pricing.models import (normalize_price_channel,
                                normalize_price_material,
                                normalize_price_size)
    channel = data.get("channel") or data.get("price_for") \
        or data.get("channel_type")
    if channel not in (None, ""):
        data["channel"] = normalize_price_channel(channel)
    material = data.get("material_type") or data.get("material")
    if material not in (None, ""):
        data["material_type"] = normalize_price_material(material)
    size = data.get("product_size") or data.get("pack_size") \
        or data.get("pack_size_kg") or data.get("size")
    if size not in (None, ""):
        data["product_size"] = normalize_price_size(size)
    if data.get("price_per_unit") in (None, ""):
        for _a in ("price", "unit_price", "price_per_pack"):
            if data.get(_a) not in (None, ""):
                data["price_per_unit"] = data[_a]
                break
    if data.get("effective_from") in (None, ""):
        for _a in ("starts_on", "start_date", "effective_date", "date"):
            if data.get(_a) not in (None, ""):
                data["effective_from"] = str(data[_a])[:10]
                break
    elif data.get("effective_from"):
        data["effective_from"] = str(data["effective_from"])[:10]
    return None


def _normalise_direct_sale(data):
    """Owner 2026-12-26: direct-sale price is the MD-set company price,
    locked server-side. The GM enters customer + quantity; total is
    quantity x locked price; amount paid + cash/transfer derive
    full/part and the balance owing. Returns an error response or None.
    """
    from decimal import Decimal as _D, InvalidOperation as _Inv
    from pricing.models import (normalize_price_material,
                                normalize_price_size)
    material = normalize_price_material(
        data.get("material_type") or data.get("material") or "")
    if material not in ("wheat", "maize"):
        return err(422, "validation_failed", "Check the fields.",
                   {"material": ["Choose wheat or maize."]})
    data["material_type"] = material
    size = normalize_price_size(
        data.get("product_size") or data.get("pack_size")
        or data.get("pack_size_kg") or "10kg")
    data["product_size"] = size
    if not data.get("buyer_name") and (data.get("customer_name")
                                       or data.get("customer")):
        data["buyer_name"] = data.get("customer_name") or data.get("customer")
    if not str(data.get("buyer_name") or "").strip():
        return err(422, "validation_failed", "Check the fields.",
                   {"buyer_name": ["Enter the customer name."]})
    data["buyer_name"] = str(data["buyer_name"]).strip()
    try:
        qty = int(data.get("qty_sold", data.get("quantity",
                                                 data.get("packs"))))
        if qty <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return err(422, "validation_failed", "Check the fields.",
                   {"qty_sold": ["Enter the quantity sold."]})
    data["qty_sold"] = qty
    on = data.get("date") or date.today().isoformat()
    try:
        on_date = date.fromisoformat(str(on)[:10])
    except ValueError:
        on_date = date.today()
    price = _direct_sale_price(material, size, on_date) if material else None
    if price is None:
        return err(422, "direct_price_not_set",
                   "The MD has not set the direct-sale price for this "
                   "material yet. Ask the MD to set the company price.",
                   {"unit_price": ["Direct price not set by MD."]})
    price = _D(str(price)).quantize(_D("0.01"))
    data["unit_price"] = str(price)  # client price is never trusted
    total = (price * qty).quantize(_D("0.01"))
    data["total_sale_value"] = str(total)
    # Amount paid: amount_paid + payment_method, or cash/transfer split.
    def _amt(v):
        try:
            return _D(str(v)) if v not in (None, "") else None
        except _Inv:
            return None
    cash = _amt(data.get("amount_received_cash"))
    transfer = _amt(data.get("amount_received_transfer"))
    paid = _amt(data.get("amount_paid", data.get("amount_received",
                                                 data.get("paid"))))
    method = str(data.get("payment_method") or data.get("method")
                 or data.get("_payment_method") or "").lower()
    pay_status = str(data.get("payment_status")
                     or data.get("payment_type") or "").lower()
    if pay_status in ("part", "partially_paid", "part_paid"):
        pay_status = "partial"
    # Explicit payment only: amount_paid + method + full/part, or an
    # explicit cash/transfer split (which states method and amount).
    _split = cash is not None or transfer is not None
    if paid is not None and not _split:
        if method not in ("cash", "transfer", "mixed"):
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_method": ["Choose cash or transfer."]})
        if pay_status not in ("full", "partial"):
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_status": [
                           "Say whether payment is full or part."]})
        if paid < 0 or paid > total:
            return err(422, "validation_failed", "Check the fields.",
                       {"amount_paid": ["Paid cannot be more than the total."]})
        if method == "mixed":
            if cash is None or transfer is None or cash + transfer != paid:
                return err(422, "validation_failed", "Check the fields.",
                           {"payment_method": [
                               "Enter the cash and transfer amounts."]})
        else:
            cash = paid if method == "cash" else _D("0")
            transfer = paid if method == "transfer" else _D("0")
    elif _split:
        cash = cash or _D("0")
        transfer = transfer or _D("0")
        if cash < 0 or transfer < 0:
            return err(422, "validation_failed", "Check the fields.",
                       {"amount_paid": ["Enter the amount paid."]})
        paid = cash + transfer
        if paid > total:
            return err(422, "validation_failed", "Check the fields.",
                       {"amount_paid": ["Paid cannot be more than the total."]})
        method = ("cash" if cash and not transfer else
                  "transfer" if transfer and not cash else
                  "mixed" if cash and transfer else method)
        if not method:
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_method": ["Choose cash or transfer."]})
        if pay_status not in ("full", "partial"):
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_status": [
                           "Say whether payment is full or partial."]})
    else:
        return err(422, "validation_failed", "Check the fields.",
                   {"amount_paid": ["Enter the amount paid."],
                    "payment_method": ["Choose cash or transfer."],
                    "payment_status": ["Say whether payment is full or part."]})
    balance = (total - paid).quantize(_D("0.01"))
    if pay_status == "full" and balance != 0:
        return err(422, "validation_failed", "This is partial, not full.",
                   {"payment_status": ["This is partial, not full."]})
    if pay_status == "partial" and balance == 0:
        return err(422, "validation_failed", "This is full, not partial.",
                   {"payment_status": ["This is full, not partial."]})
    data["amount_received_cash"] = str(cash.quantize(_D("0.01")))
    data["amount_received_transfer"] = str(transfer.quantize(_D("0.01")))
    data["balance"] = str(balance)
    data["payment_status"] = pay_status
    data["status"] = "completed"  # no MD review/approval, ever
    data["payment_type"] = "full" if balance == 0 else "partial"
    data["_payment_method"] = method
    data["_amount_paid"] = str(paid.quantize(_D("0.01")))
    data["_expected_total"] = str(total)
    return None


def _normalise_reported_sale(data):
    """Reported sale: material/packs explicit, unit price stamped from
    the MD sales-manager price -- a client unit_price is never trusted."""
    from decimal import Decimal as _D
    from pricing.models import (normalize_price_material,
                                normalize_price_size)
    material = normalize_price_material(
        data.get("material") or data.get("material_type") or "")
    if material not in ("wheat", "maize"):
        return err(422, "validation_failed", "Check the fields.",
                   {"material": ["Choose wheat or maize."]})
    data["material"] = material
    try:
        packs = int(data.get("packs", data.get("qty_sold",
                                                 data.get("quantity"))))
        if packs <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return err(422, "validation_failed", "Check the fields.",
                   {"packs": ["Enter the packs sold."]})
    data["packs"] = packs
    size_raw = (data.get("pack_size_kg") or data.get("pack_size")
                or data.get("product_size") or "10")
    size_label = normalize_price_size(
        size_raw if str(size_raw).endswith("kg") else f"{size_raw}kg")
    try:
        size_kg = _D(size_label.replace("kg", ""))
    except Exception:
        size_kg = _D("10"); size_label = "10kg"
    data["pack_size_kg"] = str(size_kg)
    on = data.get("date") or date.today().isoformat()
    try:
        on_date = date.fromisoformat(str(on)[:10])
    except ValueError:
        return err(422, "validation_failed", "Check the fields.",
                   {"date": ["Enter a valid date."]})
    data["date"] = on_date.isoformat()
    PriceConfig = apps.get_model("pricing.PriceConfig")
    price = PriceConfig.get_active_price(
        "sales_manager", material, size_label, on_date)
    if price is None or _D(str(price)) <= 0:
        return err(422, "sales_manager_price_not_set",
                   "The MD has not set the sales manager price for this "
                   "material yet. Ask the MD to set the sales manager price.",
                   {"material": ["Price not set by MD."]})
    price = _D(str(price)).quantize(_D("0.01"))
    data["unit_price"] = str(price)
    total = (price * packs).quantize(_D("0.01"))
    data["total"] = str(total)
    data["_expected_total"] = str(total)
    # Typed customer (Sarah item 21): name required, phone optional,
    # no company customer list -- a customer_id is ignored, never
    # required and never linked.
    for _k in ("customer_id", "customer", "company_customer_id"):
        data.pop(_k, None)
    buyer = str(data.get("customer_name") or data.get("buyer_name")
                or data.get("buyer") or "").strip()
    if not buyer:
        return err(422, "validation_failed", "Check the fields.",
                   {"customer_name": ["Enter the customer's name."]})
    data["buyer"] = buyer[:200]
    data["customer_phone"] = str(
        data.get("customer_phone") or data.get("phone") or "")[:40]
    # Payment entry, when supplied, is exact against expected total.
    pay_status = str(data.get("payment_status")
                     or data.get("payment_type") or "").lower()
    if pay_status in ("part", "part_paid", "partially_paid"):
        pay_status = "partial"
    # App SM sale: credit = part payment with nothing paid now.
    _is_credit = pay_status in ("credit", "on_credit", "credit_sale")
    if _is_credit:
        pay_status = "partial"
    amount_raw = next((data[n] for n in (
        "amount_paid", "amount_received", "paid", "paid_now")
        if data.get(n) not in (None, "")), None)
    if _is_credit and amount_raw is None:
        amount_raw = "0"
    if pay_status or amount_raw is not None:
        if pay_status not in ("full", "partial"):
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_status": [
                           "Say whether payment is full or partial."]})
        try:
            paid = _D(str(amount_raw)) if amount_raw is not None else None
        except Exception:
            paid = None
        if paid is None or paid < 0 or paid > total:
            return err(422, "validation_failed", "Check the fields.",
                       {"amount_paid": [
                           "Paid cannot be more than the total."]})
        if pay_status == "full" and paid != total:
            return err(422, "validation_failed",
                       "This is partial, not full.",
                       {"payment_status": ["This is partial, not full."]})
        if pay_status == "partial" and paid == total:
            return err(422, "validation_failed",
                       "This is full, not partial.",
                       {"payment_status": ["This is full, not partial."]})
        method = str(data.get("payment_method")
                     or data.get("method") or "").lower()
        # App SM sale form has no method box; blank is accepted,
        # a supplied method must still be a real one.
        if paid > 0 and method and method not in (
                "cash", "transfer", "mixed"):
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_method": ["Choose cash or transfer."]})
        data["payment_status"] = pay_status
        data["amount_paid"] = str(paid.quantize(_D("0.01")))
        data["payment_method"] = method
    return None


def _stamp_team_pricing(data, material, require_price, user=None):
    """Stamp SM price + sales-team commission on distribution/result
    creates; client price/commission figures are never trusted.
    Returns error response or None."""
    from .team_sales import price_not_set, sm_commission_pct, sm_price
    from decimal import Decimal as _D
    on_raw = data.get("date") or date.today().isoformat()
    try:
        on = date.fromisoformat(str(on_raw)[:10])
    except ValueError:
        on = date.today()
    data["date"] = on.isoformat()
    price = sm_price(material, on) if material else None
    if require_price and (price is None or _D(str(price)) <= 0):
        return price_not_set(material)
    price = _D(str(price or 0)).quantize(_D("0.01"))
    if price > 0:
        data["unit_price"] = str(price)
        data["unit_price_piece"] = str((price / 10).quantize(_D("0.01")))
    else:
        # No MD price yet: projection stays zero on the model default;
        # a zero unit_price in the payload would trip positivity checks.
        data.pop("unit_price", None)
        data.pop("unit_price_piece", None)
    data["commission_pct"] = str(sm_commission_pct(material, on, getattr(user, "pk", None)))
    for _k in ("commission_amount", "expected_return", "gross_value",
               "net_due_to_company", "expected_company_amount"):
        data.pop(_k, None)
        data.pop(f"{_k}_id", None)
    return None


def _normalise_distribution(data, user=None):
    """Team give: member/material/qty aliases + SM pricing stamp.
    Goods can be given before the MD sets a price (projection is then
    zero); the sale itself is blocked until the price exists."""
    for _a in ("team_member_id", "member_id", "salesperson_id",
               "person_id"):
        if not data.get("sales_person_id") and data.get(_a):
            data["sales_person_id"] = data[_a]
    if isinstance(data.get("sales_person"), dict):
        data["sales_person_id"] = data["sales_person"].get("id")
    material = str(data.get("material_type") or data.get("material")
                   or "").strip().lower()
    if material:
        data["material_type"] = material
    if data.get("qty_given") is None:
        for _a in ("packs", "quantity", "qty"):
            if data.get(_a) is not None:
                data["qty_given"] = data[_a]
                break
    return _stamp_team_pricing(data, material, require_price=False, user=user)


def _normalise_warehouse_delivery(data, user):
    """Warehouse delivery (contract 2026-12-30b): MD-added warehouse
    chosen by warehouse_id (must be active), material, packs, driver
    name + phone. The MD warehouse price must be set or the delivery
    is refused 422; the price is snapshotted on the record. Legacy
    typed-name deliveries stay readable but cannot be created."""
    if not data.get("driver_name") and data.get("driver"):
        data["driver_name"] = data["driver"]
    if not data.get("driver_phone") and data.get("driver_phone_number"):
        data["driver_phone"] = data["driver_phone_number"]
    from pricing.models import normalize_price_material
    material = normalize_price_material(
        data.get("material_type") or data.get("material") or "")
    if data.get("quantity") is None:
        for _a in ("packs", "qty", "bags"):
            if data.get(_a) is not None:
                data["quantity"] = data[_a]
                break
    data["product_size"] = "10kg"
    fields = {}
    ref = data.get("warehouse_id")
    if ref in (None, "") and str(data.get("warehouse") or "").strip().isdigit():
        ref = data.get("warehouse")
    wh = None
    if not str(ref or "").strip().isdigit():
        fields["warehouse_id"] = ["Select the warehouse."]
    else:
        Warehouse = apps.get_model("finished_store.Warehouse")
        wh = Warehouse.objects.filter(pk=int(ref)).first()
        if wh is None:
            fields["warehouse_id"] = ["That warehouse was not found."]
        elif not wh.is_active:
            fields["warehouse_id"] = ["That warehouse is not active."]
    if material not in ("wheat", "maize"):
        fields["material"] = ["Choose wheat or maize."]
    else:
        data["material_type"] = material
        data["material"] = material
    if not str(data.get("driver_name") or "").strip():
        fields["driver_name"] = ["Enter the driver name."]
    if not str(data.get("driver_phone") or "").strip():
        fields["driver_phone"] = ["Enter the driver phone."]
    try:
        qty = int(data.get("quantity"))
        if qty <= 0 or str(qty) != str(data.get("quantity")).strip():
            raise ValueError
        data["quantity"] = qty
        data["packs"] = qty
    except (TypeError, ValueError):
        fields["packs"] = ["Enter the number of packs."]
        fields["quantity"] = ["Enter the number of packs."]
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)
    from .changes_20261230 import warehouse_price
    on = data.get("date")
    price = warehouse_price(material, on if isinstance(on, date) else None)
    if price is None:
        return err(422, "warehouse_price_not_set",
                   f"The MD has not set the warehouse price for "
                   f"{material} yet. Ask the MD to set it in Control "
                   f"before goods go to a warehouse.",
                   {"unit_price": ["Warehouse price is not set."],
                    "material": [material]})
    data["warehouse_id"] = wh.pk
    data.pop("warehouse", None)
    data["warehouse_name"] = wh.name
    data["state"] = wh.state or str(data.get("state") or "")
    data["delivery_state"] = data["state"]
    if not str(data.get("delivery_name") or "").strip():
        data["delivery_name"] = wh.name[:200]
    if not data.get("supply_to"):
        data["supply_to"] = data.get("receiver_name") or data.get("receiver") or wh.name
    if not data.get("supply_to_phone"):
        data["supply_to_phone"] = (data.get("receiver_phone")
                                   or data.get("phone")
                                   or data.get("driver_phone"))
    data["unit_price"] = str(price)
    return None

def _resolve_dispute(ep, pid, data, user, role, parent):
    """Dispute resolution must say where custody goes: accepted moves
    it to the receiver exactly once; returned leaves it with the
    sender. Anything else leaves the record disputed (422)."""
    res = ep["resource"]
    if res == "handovers":
        res = "finished-handovers"
    if parent is None:
        return err(404, "not_found", "Record not found.")
    # Sarah 2026-12-30: an open reject/return dispute closes only
    # through GM Settle (legacy Close review maps onto it).
    _stage = str(getattr(parent, "dispute_stage", "") or "")
    if _stage:
        from .handover_ops import settle_dispute
        try:
            _obj = settle_dispute(res, pid, data, user, role)
        except E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        out = serialize(_obj, role, user=user)
        out["locked"] = True
        if getattr(_obj, "_idempotent", False):
            out["idempotent"] = True
        return ok(out, 200)
    if not getattr(parent, "recipient_id", None):
        return err(422, "missing_receiver",
                   "Choose the receiver for this handover.",
                   {"recipient": ["Choose the receiver."]})
    if str(getattr(parent, "status", "")).lower() not in (
            "disputed", "needs_review", "review"):
        return err(409, "invalid_transition",
                   "This handover is not in dispute.")
    outcome = str(data.get("outcome") or data.get("decision")
                  or data.get("resolution") or "").strip().lower()
    reason = str(data.get("reason") or data.get("note") or "").strip()
    sender = getattr(parent, "sent_by", None) or getattr(
        parent, "sender", None) or getattr(parent, "recorded_by", None)
    if outcome in ("received", "accept", "accepted", "confirm",
                   "confirmed"):
        if res == "money-handovers":
            return err(422, "validation_failed",
                       "Record the money receipt to confirm this handover.",
                       {"outcome": ["Record the receipt instead."]})
        from .handover_ops import accept_goods
        try:
            parent = accept_goods(res, pid, {**data, "entry_type": "full"},
                                  parent.recipient, role)
        except E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        event = "handover_accepted"
    elif outcome in ("returned", "return", "reject", "rejected"):
        if not reason:
            return err(422, "validation_failed", "Check the fields.",
                       {"reason": ["Write the reason for returning."]})
        parent.status = "returned"
        parent.save(update_fields=["status"])
        event = "handover_returned"
    else:
        return err(422, "validation_failed", "Check the fields.",
                   {"outcome": [
                       "Say whether the goods were received or returned."]})
    rec = make_generic(ep, {**data, "outcome": outcome}, user, role,
                       status=parent.status)
    _notify(event, actor=user, sender=sender,
            receiver=getattr(parent, "recipient", None),
            extra_users=tuple(x for x in (sender,) if x),
            reference=f"api:{res}:{pid}",
            dedupe_suffix=f"dispute:{outcome}",
            payload={"resource": res, "record_id": pid,
                     "action": "dispute_resolved"})
    out = serialize(parent, role, user=user)
    out["event_id"] = rec.id; out["locked"] = True
    return ok(out, 200)


def _confirm_return(ep, pid, data, user, role):
    """Sender "Confirm return" (Sarah 2026-12-30 dispute flow):
    goods/money are the sender's Available again and the record
    closes; short goods need shortage confirmation, short money
    stays owing for the exact shortfall."""
    from .handover_ops import confirm_return_dispute
    try:
        obj = confirm_return_dispute(ep["resource"], pid, data, user,
                                     role)
    except E.ApiError as e:
        return err(e.status, e.code, e.message, e.fields)
    out = serialize(obj, role, user=user)
    if getattr(obj, "_idempotent", False):
        out["idempotent"] = True
    out["locked"] = True
    if obj.return_confirmed_qty is not None:
        out["return_confirmed_qty"] = format(
            obj.return_confirmed_qty, "f")
    short = getattr(obj, "_confirm_short", None)
    if short is not None:
        out["return_short_qty"] = format(
            short.normalize() if short == short.to_integral_value()
            else short, "f")
        if ep["resource"] == "money-handovers":
            out["payment_status"] = "partial"
            out["owing"] = format(short, "f")
    rec = make_generic(ep, {**data, "action": "confirm-return",
                            "parent_id": pid}, user, role,
                       parent_id=pid, status=obj.status)
    out["event_id"] = rec.id
    return ok(out, 200)


def _changes_20261230(request, ep, user, role, params, data):
    """Sarah 2026-12-30 resources: warehouse prices/accounts/payments,
    financial performance, monthly records, MD cost rates."""
    from . import changes_20261230 as C
    from decimal import Decimal as _Dec
    res, method = ep["resource"], ep["method"]
    q = request.GET
    month = q.get("month") or (data or {}).get("month")
    if month and str(month).lower() not in ("current", "last", "all") \
            and not C.parse_month(month):
        return err(422, "validation_failed", "Choose a valid month.",
                   {"month": ["Use YYYY-MM."]})
    if res == "warehouse-prices":
        if method == "GET":
            return ok({"prices": C.warehouse_prices(),
                       "unit": "per 10 kg pack",
                       "commission": None,
                       "note": "Warehouse price is separate from the "
                               "Sales Manager price. No commission."})
        # MD sets maize/wheat separately (either or both).
        PriceConfig = apps.get_model("pricing.PriceConfig")
        updates = {}
        for mat in ("maize", "wheat"):
            for key in (f"{mat}_price", f"{mat}", f"price_{mat}"):
                if (data or {}).get(key) not in (None, ""):
                    updates[mat] = data[key]
        if (data or {}).get("material") in ("maize", "wheat") and \
                (data or {}).get("price") not in (None, ""):
            updates[data["material"]] = data["price"]
        if not updates:
            return err(422, "validation_failed",
                       "Enter the maize and/or wheat warehouse price.",
                       {"maize_price": ["Enter a price."],
                        "wheat_price": ["Enter a price."]})
        fields = {}
        for mat, raw in updates.items():
            price = C.dec(raw)
            if price is None or price <= 0:
                fields[f"{mat}_price"] = ["Enter a price above zero."]
        if fields:
            return err(422, "validation_failed", "Check the fields.",
                       fields)
        eff = (data or {}).get("effective_from") or date.today()
        if isinstance(eff, str):
            try:
                eff = date.fromisoformat(eff[:10])
            except ValueError:
                eff = date.today()
        for mat, raw in updates.items():
            PriceConfig.objects.create(
                channel="warehouse", material_type=mat,
                product_size="10kg", price_per_unit=C.dec(raw),
                effective_from=eff, created_by=user,
                notes="Warehouse price (MD, 2026-12-30)")
        _config_changed(user, "api:warehouse-prices",
                        {"kind": "warehouse-prices"})
        return ok({"prices": C.warehouse_prices(),
                   "unit": "per 10 kg pack"})
    if res == "warehouse-accounts":
        accounts = C.warehouse_accounts(month=month)
        total_out = sum((C.dec(a["outstanding"], _Dec("0"))
                         for a in accounts), _Dec("0"))
        return ok({"warehouses": accounts, "month": month,
                   "total_outstanding": C.money_s(total_out),
                   "prices": C.warehouse_prices()},
                  count=len(accounts))
    if res == "warehouse-payments":
        Payment = apps.get_model("api_v1.WarehousePayment")
        if method == "GET":
            qs = Payment.objects.all()
            if q.get("warehouse"):
                qs = qs.filter(warehouse_key=C.warehouse_key(
                    q["warehouse"]))
            if month:
                bounds = C.parse_month(month)
                qs = qs.filter(date__gte=bounds[0], date__lte=bounds[1])
            rows = [serialize(o, role, user=user) for o in qs[:500]]
            return ok(rows, count=len(rows))
        # POST: MD or GM records money received from a warehouse.
        # With a material this is the money-first warehouse result
        # (2026-12-30f): same caps, packs sold from money, no
        # double count. Without one it stays the legacy payment.
        if str((data or {}).get("material")
               or (data or {}).get("material_type") or "").strip():
            from .contract_b import warehouse_results as _wr
            _mapped = dict(data or {})
            if _mapped.get("amount_paid") in (None, ""):
                _mapped["amount_paid"] = _mapped.get("amount")
            _resp = _wr(request, {"method": "POST",
                                  "path": "/warehouse-results/"},
                        user, role, params, _mapped)
            if _resp.status_code in (200, 201):
                _body = json.loads(_resp.content)
                _body["data"]["outstanding"] = \
                    _body["data"].get("outstanding")
                return JsonResponse(_body, status=_resp.status_code)
            return _resp
        name = str((data or {}).get("warehouse_name")
                   or (data or {}).get("warehouse") or "").strip()
        if not name:
            return err(422, "validation_failed",
                       "Select the warehouse.",
                       {"warehouse_name": ["Select the warehouse."]})
        account = C.warehouse_account(name)
        if account is None:
            return err(422, "validation_failed",
                       "That warehouse has no goods record.",
                       {"warehouse_name": ["No goods given to this "
                                           "warehouse."]})
        outstanding = C.dec(account["outstanding"], _Dec("0"))
        # Full/Partial derived from money vs amount owed, same as
        # the material result (Sarah 2027-01-01); "auto"/blank or
        # a mismatched label is accepted and corrected.
        ptype = str((data or {}).get("payment_type")
                    or (data or {}).get("type") or "").lower()
        amount = C.dec((data or {}).get("amount")
                       or (data or {}).get("amount_paid"))
        if outstanding <= 0:
            return err(422, "nothing_owed",
                       "This warehouse owes nothing.",
                       {"amount": ["Nothing is owed."]})
        if amount is None and ptype in ("full", "auto", ""):
            amount = outstanding
        if amount is None or amount <= 0:
            return err(422, "validation_failed",
                       "Enter the amount received.",
                       {"amount": ["Enter an amount above zero."]})
        if amount > outstanding:
            return err(422, "validation_failed",
                       "Never accept more than is owed.",
                       {"amount": [f"Amount owed is "
                                   f"{C.money_s(outstanding)}."]})
        ptype = "full" if amount == outstanding else "partial"
        pay_date = (data or {}).get("date") or date.today()
        if isinstance(pay_date, str):
            try:
                pay_date = date.fromisoformat(pay_date[:10])
            except ValueError:
                return err(422, "validation_failed",
                           "Choose a valid date.",
                           {"date": ["Use YYYY-MM-DD."]})
        act = getattr(request, "_act_as", None)
        obj = Payment.objects.create(
            warehouse_name=account["warehouse_name"],
            warehouse_key=account["warehouse_key"], amount=amount,
            payment_type=ptype,
            method=str((data or {}).get("method") or "")[:30],
            date=pay_date, note=str((data or {}).get("note") or ""),
            recorded_by_id=(act["actor_id"] if act else user.pk),
            recorded_by_name=(act["actor_name"] if act else
                              getattr(user, "full_name", "") or ""),
            recorded_by_role=(act["acted_role"] if act else role),
            acted_role=(act["acted_role"] if act else ""),
            on_behalf_of_id=(act["target_id"] if act else None),
            on_behalf_of_name=(act["staff_name"] if act else ""))
        out = serialize(obj, role, user=user)
        out["account"] = C.warehouse_account(name)
        out["outstanding"] = out["account"]["outstanding"]
        return ok(out, 201)
    if res == "financial-performance":
        if role != "md":
            return err(403, "forbidden_role",
                       "Financial Performance is for the Managing "
                       "Director only.")
        if role in ("md", "gm"):
            C.ensure_month_rollover()
        return ok(C.financial_performance(month))
    if res == "monthly":
        Summary = apps.get_model("api_v1.MonthlySummary")
        if method == "POST":  # close a month (MD)
            target = month or C.shift_month(C.current_month(), -1)
            obj = C.close_month(target, user=user)
            if obj is None:
                return err(422, "validation_failed",
                           "Choose a valid month.",
                           {"month": ["Use YYYY-MM."]})
            return ok({"month": obj.month, "summary": obj.summary,
                       "opening": obj.opening,
                       "next_month": C.shift_month(obj.month, 1)})
        pid = params.get("id")
        if pid:
            if not C.parse_month(pid):
                return err(422, "validation_failed",
                           "Choose a valid month.",
                           {"month": ["Use YYYY-MM."]})
            obj = Summary.objects.filter(month=pid).first()
            from .month_scope import snapshot_balances as _snap
            _opening_snap = _snap(pid, "opening")
            _closing_snap = _snap(pid, "closing")
            return ok({
                "month": pid,
                "summary": obj.summary if obj else C.month_summary(pid),
                "opening": obj.opening if obj else None,
                # Flat opening/closing per balance key from the
                # month-end snapshots; null when no snapshot exists
                # (unknown -- never zero, never current stock).
                "opening_balances": (_opening_snap or {}).get(
                    "balances"),
                "closing_balances": (_closing_snap or {}).get(
                    "balances"),
                "closed": obj is not None,
                "is_current": pid == C.current_month(),
            })
        C.ensure_month_rollover()
        rows = [{"month": o.month, "summary": o.summary,
                 "opening": o.opening, "automatic": o.automatic}
                for o in Summary.objects.all()[:36]]
        return ok({"current_month": C.current_month(),
                   "months": C.month_options(),
                   "summaries": rows,
                   "opening": C._opening_position()})
    if res == "cost-rates":
        if method == "GET":
            return ok(C.cost_rates())
        # MD Control costs (contract 2026-12-30b): raw maize/wheat per
        # bag, empty sack per pack, labour + ONE cleaner rate per bag
        # (Labour page). There is no staff cost: sending one is refused.
        data = data or {}
        if any(data.get(k) not in (None, "") for k in
               ("staff_cost_per_bag", "staff_per_bag", "staff_cost")):
            return err(422, "validation_failed",
                       "There is no separate staff cost. Labour and "
                       "cleaner costs are set on the Labour page.",
                       {"staff_cost_per_bag": ["No staff cost exists."]})
        eff = data.get("effective_from") or date.today()
        if isinstance(eff, str):
            try:
                eff = date.fromisoformat(eff[:10])
            except ValueError:
                eff = date.today()
        def _val(*keys):
            for k in keys:
                if data.get(k) not in (None, ""):
                    return C.dec(data[k])
            return None
        pack_v = _val("empty_sack_cost_per_pack", "empty_sack_cost",
                      "packaging_cost_per_pack", "cost_per_sack",
                      "packaging_cost", "packaging_per_pack")
        nylon_v = _val("nylon_cost_per_piece", "nylon_cost")
        labour_v = _val("labour_cost_per_bag", "labour_per_bag",
                        "labour_cost_per_sack", "labour_cost")
        cleaner_v = _val("cleaner_per_bag", "cleaner_cost_per_bag",
                         "cleaning_cost_per_bag", "cleaning_per_bag")
        bill_v = _val("bill_cost_per_bag", "bill_per_bag",
                      "electricity_cost_per_bag", "electricity_per_bag",
                      "bill_cost", "electricity_cost")
        # Legacy per-material cleaner spellings collapse to the single
        # rate only when they agree; different values are refused.
        per_mat = [v for v in (_val("cleaning_maize_per_bag",
                                    "cleaning_cost_maize"),
                               _val("cleaning_wheat_per_bag",
                                    "cleaning_cost_wheat"))
                   if v is not None]
        if per_mat:
            if len(set(per_mat)) > 1:
                return err(422, "validation_failed",
                           "There is one cleaner cost per bag, not "
                           "separate maize and wheat cleaner costs.",
                           {"cleaner_per_bag": ["Set one cleaner cost."]})
            cleaner_v = per_mat[0]
        raw_v = {}
        for mat in ("maize", "wheat"):
            v = _val(f"raw_{mat}_cost_per_bag", f"raw_cost_{mat}",
                     f"{mat}_raw_cost_per_bag", f"raw_material_{mat}_per_bag")
            if v is not None:
                raw_v[mat] = v
        raw_dict = data.get("raw_material_cost_per_bag") or data.get("raw_cost_per_bag")
        if isinstance(raw_dict, dict):
            for mat in ("maize", "wheat"):
                if raw_dict.get(mat) not in (None, ""):
                    raw_v[mat] = C.dec(raw_dict[mat])
        fields = {}
        for label, v in (("empty_sack_cost_per_pack", pack_v),
                         ("labour_per_bag", labour_v),
                         ("bill_per_bag", bill_v),
                         ("cleaner_per_bag", cleaner_v)):
            if v is not None and v < 0:
                fields[label] = ["Enter zero or more."]
        if pack_v is not None and pack_v == 0:
            fields["empty_sack_cost_per_pack"] = [
                "Enter an empty sack cost above zero."]
        for mat, v in raw_v.items():
            if v is None or v < 0:
                fields[f"raw_{mat}_cost_per_bag"] = ["Enter zero or more."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        if pack_v is not None or nylon_v is not None:
            cur = C.cost_rates()
            apps.get_model("pricing.PackagingCostConfig").objects.create(
                cost_per_sack=pack_v if pack_v is not None else
                C.dec(cur["packaging_cost_per_pack"], _Dec("0")),
                nylon_cost_per_piece=nylon_v if nylon_v is not None else
                C.dec(cur["nylon_cost_per_piece"], _Dec("0")),
                effective_from=eff, created_by=user)
        if labour_v is not None or cleaner_v is not None or bill_v is not None:
            # Each cost independently (Sarah 2027-01-01): the row
            # carries only the rate changed; the others keep their
            # current value or stay not set -- never filled with
            # the current value or an invented zero.
            apps.get_model("api_v1.LabourRate").objects.create(
                labour_per_bag=labour_v,
                cleaner_per_bag=cleaner_v,
                bill_per_bag=bill_v,
                effective_at=timezone.now(), created_by_id=user.pk,
                created_by_name=getattr(user, "full_name", "") or "")
            if labour_v is not None:
                apps.get_model("pricing.LabourCostConfig").objects.create(
                    labour_cost_per_sack=labour_v, effective_from=eff,
                    created_by=user)
            if cleaner_v is not None:
                for mat in ("maize", "wheat"):
                    apps.get_model("pricing.CleaningCostConfig").objects.create(
                        material_type=mat, cleaning_cost_per_bag=cleaner_v,
                        effective_from=eff, created_by=user)
        if pack_v is not None and pack_v == 0:
            fields["empty_sack_cost_per_pack"] = [
                "Enter an empty sack cost above zero."]
        for mat, v in raw_v.items():
            apps.get_model("api_v1.RawMaterialCost").objects.create(
                material=mat, cost_per_bag=v, effective_from=eff,
                created_by_id=user.pk)
        _config_changed(user, "api:cost-rates", {"kind": "cost-rates"})
        return ok(C.cost_rates())
    return None


def handle(request, ep, user, role, params):
    # GM expenses forbidden completely (Sarah 2026-12-30d, replaces
    # GM history-only): every expense endpoint is MD only, reads too.
    if ep["resource"] == "expenses" and role != "md":
        return err(403, "forbidden_role",
                   "Expenses are for the Managing Director only.")
    kind, method, data = ep["kind"], ep["method"], body_of(request)
    if isinstance(data, dict):
        for _k in ("pin", "signature", "challenge_id", "signature_method",
                   "signing_method", "fingerprint", "biometric"):
            data.pop(_k, None)
    model = bound_model(ep)
    pid = params.get("id") or params.get("sale") or params.get("stage") or params.get("code") or params.get("ref")

    if ep["resource"] in ("warehouses", "warehouse-accounts",
                          "warehouse-results", "warehouse-returns",
                          "labour", "commission", "bran-payments",
                          "records-history",
                          "reverse-acceptance-requests"):
        from .contract_b import handle_contract
        _cb = handle_contract(request, ep, user, role, params, data)
        if _cb is not None:
            return _cb
    if ep["resource"] == "prices" and method in ("POST", "PUT",
                                                  "PATCH"):
        # Set/edit one price independently (Sarah 2027-01-01):
        # POST sets, PUT/PATCH edits -- each writes a new version
        # row for that channel/material/size only, other prices
        # untouched, old records keep their snapshot.
        _normalise_price(data)
        _fields = {}
        if data.get("channel") not in ("sales_manager", "company",
                                        "warehouse"):
            _fields["channel"] = [
                "Choose Sales Manager, Company or Warehouse."]
        if data.get("material_type") not in ("maize", "wheat"):
            _fields["material_type"] = ["Choose maize or wheat."]
        from decimal import Decimal as _Dp, InvalidOperation as _Ip
        try:
            _price = _Dp(str(data.get("price_per_unit")))
            if _price <= 0:
                raise _Ip
        except Exception:
            _price = None
            _fields["price_per_unit"] = ["Enter a price above zero."]
        if _fields:
            return err(422, "validation_failed", "Check the fields.",
                       _fields)
        _eff = data.get("effective_from") or date.today().isoformat()
        try:
            _eff = date.fromisoformat(str(_eff)[:10])
        except ValueError:
            _eff = date.today()
        _obj = apps.get_model("pricing.PriceConfig").objects.create(
            channel=data["channel"],
            material_type=data["material_type"],
            product_size=data.get("product_size") or "10kg",
            price_per_unit=_price, effective_from=_eff,
            created_by=user, notes=str(data.get("notes") or ""))
        _config_changed(user, f"api:prices:{_obj.pk}",
                        {"kind": "price", "channel": _obj.channel,
                         "material": _obj.material_type})
        _out = serialize(_obj, role, user=user)
        _out["price_channel"] = _obj.channel
        return ok(_out, 201 if method == "POST" else 200)
    if ep["resource"] in ("warehouse-prices",
                          "warehouse-payments", "financial-performance",
                          "monthly", "cost-rates"):
        _chg = _changes_20261230(request, ep, user, role, params, data)
        if _chg is not None:
            return _chg
    if ep["path"] == "/api/v1/notifications/remind/" and method == "POST":
        # Pass 3: re-notify only the responsible person (fail-closed
        # in notifications.remind_responsible).
        from .notifications import remind_responsible
        _status, _payload = remind_responsible(user, role, data)
        if _status >= 400:
            return err(_status, _payload["code"], _payload["message"],
                       _payload.get("fields"))
        return ok(_payload)
    if ep.get("source") == "role-management":
        from .role_management import handle_role_management
        return handle_role_management(request, ep, user, role, params, data)
    if ep.get("source") == "custody-batch":
        from .custody import handle_custody
        return handle_custody(request, ep, user, role, params, data)
    if ep["path"].endswith("/shortage-decision/") and method == "POST":
        from .handover_ops import shortage_decision
        try:
            _obj = shortage_decision(ep["resource"], pid, data, user, role)
        except E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        if ep["resource"] == "bran-collections":
            from .custody import _bran_out, bran_balance
            _out = _bran_out(_obj, user, role)
            _out["bran_balance"] = bran_balance()
            return ok(_out)
        return ok(serialize(_obj, role, user=user))
    # Team members/sales (owner 2026-12-27): picker list carries goods
    # in hand; team sale stamps SM price/commission server-side.
    if ep["path"].startswith("/api/v1/team-sales/") or \
            ep["path"].startswith("/api/v1/team-members/"):
        from .team_sales import team_members, team_sales
        if ep["path"].startswith("/api/v1/team-sales/"):
            return team_sales(request, ep, user, role, params, data)
        return team_members(request, ep, user, role, params, data)
    if ep.get("source") == "v2-gaps":
        from .gaps import handle_v2
        _v2 = handle_v2(request, ep, user, role, params, data)
        if isinstance(_v2, tuple) and _v2[0] == "paginate":
            page, meta = paginate(request, _v2[1])
            return ok(page, **meta)
        if isinstance(_v2, tuple) and _v2[0] == "preferences":
            if method == "PUT":
                prefs = data.get("preferences") if isinstance(data.get("preferences"), dict) else data
                return ok({"preferences": _save_preferences(user, prefs)})
            return ok({"preferences": _get_preferences(user)})
        if isinstance(_v2, tuple) and _v2[0] == "cleaning_close":
            return _close_cleaning_job(user, role, data, _v2[1])
        if _v2 is not None:
            return _v2
    if kind == "special":
        return special(request, ep, user, role, params)
    if ep["path"] in ("/api/v1/receipts/{code}/", "/api/v1/receipts/{ref}/"):
        from .gaps import receipt_lookup
        found = receipt_lookup(pid, full=user is not None, user=user, role=role)
        if found == "invalid":
            return err(422, "invalid_qr",
                       "This QR code is not a genuine Noor receipt.")
        if not found:
            return err(404, "receipt_not_found", "Receipt not found.")
        return ok(found)
    if kind == "aggregate":
        return aggregate(request, ep, user, role, params)

    if ep["resource"] == "devices":
        device_id = request.headers.get("X-Device-Id") or data.get("device_id") or "default"
        dev = Device.objects.filter(user_id=user.pk, device_id=device_id).first()
        if method == "PATCH":
            # Signing removed: legacy public_key is ignored.
            data.pop("public_key", None)
            if "push_token" in data and not data.get("push_token"):
                _device_call("unregister_device", user, device_id)
                dev = Device.objects.filter(user_id=user.pk, device_id=device_id).first()
                if dev is None:
                    dev = Device.objects.create(user_id=user.pk, device_id=device_id)
                dev.push_token = ""
            else:
                token = data.get("push_token", dev.push_token if dev else "")
                platform = data.get("platform", dev.platform if dev else "")
                _ok, _result = _device_call("register_device", user, device_id,
                                            push_token=token or "", platform=platform or "")
                dev = _result if isinstance(_result, Device) else \
                    Device.objects.filter(user_id=user.pk, device_id=device_id).first()
                if dev is None:
                    dev, _created = Device.objects.get_or_create(user_id=user.pk, device_id=device_id)
                    dev.push_token = token or ""; dev.platform = platform or ""
            if "biometric_enabled" in data: dev.biometric_enabled = data["biometric_enabled"]
            if "platform" in data: dev.platform = data["platform"]
            dev.save()
            out = serialize(dev, role)
            out["notifications_unread"] = _unread_count(user)
            out["unread_count"] = out["notifications_unread"]
            # Registering re-sent push for recent unread (core); report it.
            out["catch_up"] = getattr(dev, "catch_up", None)
            return ok(out)
        dev, _created = Device.objects.get_or_create(user_id=user.pk, device_id=device_id)
        out = serialize(dev, role)
        out["notifications_unread"] = _unread_count(user)
        out["unread_count"] = out["notifications_unread"]
        return ok(out)
    if ep["resource"] == "notifications":
        if ep["path"].endswith("read-all/"):
            from django.utils import timezone as _tz
            # All rows incl. legacy suppressed FYI, so no phantom remains.
            marked = Notification.objects.filter(
                user_id=user.pk, is_read=False).update(
                    is_read=True, read_at=_tz.now())
            prefs = _save_preferences(user, data["preferences"]) \
                if isinstance(data.get("preferences"), dict) else _get_preferences(user)
            unread = _unread_count(user)  # recount, never assume
            return ok({"status": "all_read", "unread_count": unread,
                       "notifications_unread": unread,
                       "marked_read": marked, "preferences": prefs})
        if kind == "action":
            n = Notification.objects.filter(pk=pid, user_id=user.pk).first()
            if not n: return err(404, "not_found", "Notification not found.")
            from django.utils import timezone as _tz
            if not n.is_read:
                n.is_read = True
                if n.read_at is None:
                    n.read_at = _tz.now()
                n.save(update_fields=["is_read", "read_at"])
            out = serialize(n, role)
            if isinstance(data.get("preferences"), dict):
                out["preferences"] = _save_preferences(user, data["preferences"])
            out["unread_count"] = _unread_count(user)
            out["notifications_unread"] = out["unread_count"]
            return ok(out)
    if ep["resource"] == "attachments" and method == "POST":
        f = request.FILES.get("file")
        if not f:
            return err(422, "validation_failed", "A real file is required.", {"file": ["Upload a file."]})
        if f and f.size > 5 * 1024 * 1024:
            return err(422, "file_too_large", "File is over 5 MB.", {"file": ["Maximum 5 MB."]})
        try:
            validate_attachment(getattr(f, "name", data.get("filename","")),
                getattr(f, "content_type", data.get("content_type","")), getattr(f, "size", data.get("size_bytes",0)) or 0)
        except AttachmentValidationError as e:
            return err(422, "validation_failed", "Attachment is not valid.", e.fields)
        att = Attachment.objects.create(file=f, filename=getattr(f, "name", data.get("filename", "")),
            content_type=getattr(f, "content_type", ""), size_bytes=getattr(f, "size", 0), owner_id=user.pk)
        return ok({"id": str(att.id), "filename": att.filename, "size_bytes": att.size_bytes,
                   "locked": True, "private": True}, 201)
    if ep["resource"] == "exports" and method == "POST":
        # MD report export: format=csv (default, app contract) or
        # format=pdf (pass 3, stdlib-generated in gaps.py). The CSV
        # snapshot is stored either way; PDF downloads regenerate
        # from it, so both formats carry identical rows.
        from .gaps import build_export_csv, pdf_from_csv_text
        report = str(data.get("report", "weekly")).lower()
        fmt = str(data.get("format") or data.get("fmt") or "csv").lower()
        if fmt not in ("csv", "pdf"):
            return err(422, "validation_failed",
                       "Choose CSV or PDF.",
                       {"format": ["Choose csv or pdf."]})
        csv_text, row_count = build_export_csv(report, data)
        if csv_text is None:
            return err(422, "validation_failed",
                       "Choose a report to export.",
                       {"report": ["Choose a report."]})
        job = ExportJob.objects.create(requested_by=user.pk, report=report,
                                       fmt=fmt, params=data, status="ready",
                                       csv_text=csv_text)
        out = serialize(job, role); out.pop("csv_text", None)
        out["rows"] = row_count; out["format"] = fmt
        if fmt == "pdf":
            pdf = pdf_from_csv_text(
                csv_text, "Noor Foods - %s report" % report.title())
            out["pdf_base64"] = base64.b64encode(pdf).decode("ascii")
            out["filename"] = f"noor-{report}-{job.pk}.pdf"
            out["content_type"] = "application/pdf"
        else:
            out["csv"] = csv_text
        ApiRecord.objects.create(kind="export", reference=str(job.id), status="ready",
            payload={"report": job.report, "rows": row_count}, owner_id=user.pk, owner_role=role)
        return ok(out, 201)

    if ep["resource"] == "warehouses":
        # Typed warehouse name on each delivery wins: no picker list,
        # no create/edit. List stays an empty list for old app builds.
        if kind == "list":
            return ok([], count=0, next_cursor=None, limit=0)
        return err(422, "warehouse_typed_name",
                   "Type the warehouse name on each delivery. "
                   "There is no warehouse list to choose from.")
    if kind == "list":
        if ep["resource"] == "staff" and role != "md":
            return err(403, "forbidden_role", "Staff list is for the MD only.")
        _catch_up = None
        if ep["resource"] == "notifications":
            items, _catch_up = _notifications_catch_up(request, user, role)
            if items is None:
                return _catch_up
            page, meta = paginate(request, items)
        elif model is not None:
            try:
                _qs = filtered_qs(request, model)
                # Expenses never reach here for non-MD (403 above).
                if ep["resource"] in ("production-handovers", "finished-handovers",
                                      "sales-handovers", "direct-sales-issues",
                                      "money-handovers"):
                    # Receiver sees handovers addressed to them, sender
                    # sees theirs; MD/GM keep oversight of all. The
                    # ?box=incoming|outgoing filter (or ?incoming=1)
                    # gives the exact pending queue for this staff.
                    def _sender_id(o):
                        return getattr(o, "sent_by_id", None) or \
                            getattr(o, "sender_id", None)
                    _box = str(request.GET.get("box") or "").lower()
                    if request.GET.get("incoming") in ("1", "true", "yes"):
                        _box = "incoming"
                    if _box == "incoming":
                        _qs = [o for o in _qs
                               if getattr(o, "recipient_id", None) == user.pk]
                    elif _box == "outgoing":
                        _qs = [o for o in _qs if _sender_id(o) == user.pk]
                    elif role not in ("md", "gm"):
                        _qs = [o for o in _qs
                               if getattr(o, "recipient_id", None) == user.pk
                               or _sender_id(o) == user.pk]
                    _objects = list(_qs)
                else:
                    _objects = list(_qs)
            except Exception:
                _objects = list(generic_qs(ep, user, role))
            # Serialise only the requested page (limit<=100), never
            # all 500 rows then throw most away (2026-12-29d 7).
            _page_objects, meta = paginate(request, _objects)
            if ep["resource"] == "targets":
                from .target_rewards import target_out
                page = [target_out(o, role) for o in _page_objects]
            else:
                page = [serialize(o, role, user=user)
                        for o in _page_objects]
            items = page
        else:
            _objects = list(generic_qs(ep, user, role))
            _page_objects, meta = paginate(request, _objects)
            page = [serialize(o, role, user=user)
                    for o in _page_objects]
            items = page
        if ep["resource"] == "notifications":
            meta["unread_count"] = _unread_count(user)
            meta["needs_action_count"] = _needs_action_count(user)
            meta["notifications_unread"] = meta["unread_count"]
            meta["preferences"] = _get_preferences(user)
            if _catch_up is not None:
                _catch_up["returned"] = len(page)
                _catch_up["next_cursor"] = meta.get("next_cursor")
                _catch_up["has_more"] = bool(
                    meta.get("next_cursor")
                    or _catch_up["total"] > meta.get("total", 0))
                _catch_up["unread_count"] = meta["unread_count"]
                _catch_up["needs_action_count"] = meta[
                    "needs_action_count"]
                _catch_up["notifications_unread"] = meta["unread_count"]
                meta["catch_up"] = _catch_up
        return ok(page, **meta)

    if ep["resource"] == "attachments" and method == "GET":
        from .gaps import attachment_download
        return attachment_download(
            user, role, pid,
            download=ep["path"] != "/api/v1/attachments/{id}/")
    if kind == "detail":
        obj = None
        if model is not None:
            try: obj = model.objects.filter(pk=pid).first()
            except Exception: obj = None
        if obj is None:
            obj = ApiRecord.objects.filter(kind=ep["resource"], pk=pid).first() if str(pid).isdigit() else \
                  ApiRecord.objects.filter(reference=pid).first()
        if obj is None:
            return err(404, "not_found", "Record not found.")
        if ep["resource"] == "notifications" and method == "GET":
            # Opening a notification marks it read immediately and
            # returns the fresh unread count. It decides nothing:
            # an undecided record stays in Needs your action.
            if getattr(obj, "user_id", None) != user.pk:
                return err(404, "not_found", "Notification not found.")
            if not getattr(request, "_view_as", None):
                from .notifications import mark_notification_read
                mark_notification_read(obj)
            out = serialize(obj, role, user=user)
            out["unread_count"] = _unread_count(user)
            out["needs_action_count"] = _needs_action_count(user)
            out["notifications_unread"] = out["unread_count"]
            return ok(out)
        if ep["resource"] in ("production-handovers", "finished-handovers",
                              "sales-handovers", "direct-sales-issues",
                              "money-handovers") and role not in ("md", "gm") \
                and hasattr(obj, "recipient_id") \
                and user.pk not in (obj.recipient_id,
                                    getattr(obj, "sent_by_id", None),
                                    getattr(obj, "sender_id", None)):
            return err(403, "forbidden_role", "This handover is not yours.")
        if ep["resource"] == "targets":
            from .target_rewards import target_out
            return ok(target_out(obj, role))
        if ep["resource"] == "staff" and method == "GET":
            # Staff detail with real balances + history (29c 22).
            from . import aggregates as _AG
            _fig = _AG.custodian_figures(obj.pk)
            from .custody import custody_history, custody_payload
            _payload = custody_payload(obj)
            out = serialize(obj, role, user=user)
            out.update({
                "name": _fig.get("name"),
                "staff_name": _fig.get("staff_name"),
                "initials": _fig.get("initials"),
                "role": _fig.get("role"),
                "role_title": _fig.get("role_title"),
                "role_label": _fig.get("role_label"),
                "holdings": _fig.get("holdings"),
                "balances": _payload["balances"],
                "totals": _payload["totals"],
                "history": custody_history(obj),
                "custody": _payload,
                "figures": _fig,
            })
            return ok(out)
        return ok(serialize(obj, role, user=user))

    if kind in ("create", "config_write"):
        # Normalise first so credit/money checks see server figures
        # (locked direct price, derived balance), not client claims.
        if method == "POST" and data.get("credit_amount") is not None:
            # Credit block is reported before field validation so the
            # MD alert fires even on an incomplete credit sale.
            try:
                enforce_write(ep, data, user, role)
            except E.ApiError as e:
                if e.code in ("credit_limit_exceeded",
                              "credit_override_forbidden"):
                    _notify_credit_blocked(ep, data, user, role)
                    return err(e.status, e.code, e.message, e.fields)
        if ep["resource"] == "direct-sales" and method == "POST":
            _ds_err = _normalise_direct_sale(data)
            if _ds_err is not None:
                return _ds_err
        if ep["resource"] == "warehouse-deliveries" and method == "POST":
            _wh_err = _normalise_warehouse_delivery(data, user)
            if _wh_err is not None:
                return _wh_err
        if ep["resource"] == "reported-sales" and method == "POST":
            _rs_err = _normalise_reported_sale(data)
            if _rs_err is not None:
                return _rs_err
        if ep["resource"] == "prices" and method == "POST":
            _normalise_price(data)
        if ep["resource"] == "distributions" and method == "POST":
            _dist_err = _normalise_distribution(data, user)
            if _dist_err is not None:
                return _dist_err
        try: enforce_write(ep, data, user, role)
        except E.ApiError as e:
            if e.code in ("credit_limit_exceeded", "credit_override_forbidden"):
                _notify_credit_blocked(ep, data, user, role)
            return err(e.status, e.code, e.message, e.fields)
        if ep["resource"] in ("sales-handovers",
                              "direct-sales-issues") and method == "POST":
            if data.get("packs") in (None, "") and \
                    data.get("quantity") not in (None, ""):
                data["packs"] = data["quantity"]
            if not data.get("material") and data.get("material_type"):
                data["material"] = data["material_type"]
        if method == "POST":
            _recip_err = _bind_handover_recipient(ep, data, user, role)
            if _recip_err is not None:
                return _recip_err
        if ep["resource"] in ("sales-handovers",
                              "direct-sales-issues") and method == "POST":
            # MD locked price, server-side (2026-12-29c 7): the
            # handover value comes from the MD price for the
            # recipient channel/material/pack size. No price set is
            # a clear 422, never a silent empty price.
            _recip = _user_by_id(data.get("recipient_id")
                                 or data.get("recipient"))
            _recip_role = A.role_of(_recip) if _recip else None
            _channel = ("sales_manager"
                        if _recip_role == "sales_manager"
                        else "company")
            _material = str(data.get("material")
                            or data.get("material_type") or "").lower()
            _size = data.get("pack_size_kg") or data.get("pack_size") \
                or data.get("product_size") or 10
            try:
                from decimal import Decimal as _D
                _size_d = _D(str(_size).replace("kg", ""))
            except Exception:
                _size_d = _D("10")
            from .aggregates import _md_pack_price
            _price = _md_pack_price(_channel, _material, _size_d) \
                if _material in ("maize", "wheat") else None
            if _price is None:
                _who = ("Sales Manager" if _channel == "sales_manager"
                        else "Company direct")
                return err(
                    422, "md_price_not_set",
                    f"The MD has not set the {_who} price for "
                    f"{_material or 'this material'} "
                    f"{_size_d:f}kg packs yet. "
                    "Ask the MD to set the price first.",
                    {"unit_price": [
                        "MD price is not set for this material and "
                        "pack size."],
                     "price_per_pack": [
                        "MD price is not set for this material and "
                        "pack size."]})
            data["unit_price"] = format(_price, "f")
            data["price_per_pack"] = format(_price, "f")
            data["price_channel"] = _channel
        if ep["resource"] == "targets" and method in ("POST", "PUT"):
            _bk = str(data.get("bonus_kind") or "").strip().lower()
            if _bk:
                if _bk not in ("none", "percentage", "fixed"):
                    return err(422, "validation_failed",
                               "Choose the bonus type.",
                               {"bonus_kind": ["Choose none, percentage or fixed."]})
                data["bonus_kind"] = _bk
                if _bk == "none":
                    data["reward_amount"] = "0"
                    data["bonus_percent"] = None
                elif _bk == "percentage":
                    from decimal import Decimal as _Db
                    try:
                        _bp = _Db(str(data.get("bonus_percent")))
                    except Exception:
                        _bp = None
                    if _bp is None or _bp <= 0 or _bp > 100:
                        return err(422, "validation_failed",
                                   "Enter the bonus percentage.",
                                   {"bonus_percent": ["Enter a percentage between 0 and 100."]})
                elif _bk == "fixed" and not data.get("reward_amount"):
                    return err(422, "validation_failed",
                               "Enter the fixed bonus amount.",
                               {"reward_amount": ["Enter the bonus amount."]})
        if ep["resource"] == "staff" and method == "POST":
            return create_staff(data, user, role)
        if ep["resource"] == "milling-records" and method == "POST":
            from .custody import milling_create
            return milling_create(user, role, data)
        if ep["resource"] == "packaging-records" and method == "POST":
            from .custody import packaging_create
            return packaging_create(user, role, data)
        if ep["resource"] == "commissions" and method == "PUT":
            # MD sets % per pack: new effective-dated version row, never
            # overwriting another material/size row.
            from .custody import commission_config_create
            return commission_config_create(request, ep, user, role, data, None)
        # Server-owned money snapshots: client figures are never trusted.
        if ep["resource"] in ("reported-sales", "direct-sales",
                              "money-handovers", "targets"):
            for _k in ("commission_pct", "commission_amount",
                       "expected_company_amount", "expected_amount",
                       "variance_amount", "confirmation_flag",
                       "reward_status", "reward_paid_by", "reward_paid_at",
                       "target_hit_at"):
                data.pop(_k, None)
                data.pop(f"{_k}_id", None)
        if ep["resource"] == "direct-sales" and method == "POST":
            _ds_err = _normalise_direct_sale(data)
            if _ds_err is not None:
                return _ds_err
        if ep["resource"] == "warehouse-deliveries" and method == "POST":
            _wh_err = _normalise_warehouse_delivery(data, user)
            if _wh_err is not None:
                return _wh_err
        if ep["resource"] == "reported-sales" and method == "POST":
            _rs_err = _normalise_reported_sale(data)
            if _rs_err is not None:
                return _rs_err
        if ep["resource"] == "prices" and method == "POST":
            _normalise_price(data)
        if ep["resource"] == "distributions" and method == "POST":
            _dist_err = _normalise_distribution(data, user)
            if _dist_err is not None:
                return _dist_err
        if method == "POST":
            _name_err, _existing_name = _normalise_name_payload(ep, data)
            if _name_err is not None:
                return _name_err
            if _existing_name is not None:
                return ok(serialize(_existing_name, role, user=user), 200)
        if model is not None and ep["resource"] not in ("notifications",):
            try:
                if method == "PUT" and kind == "config_write":
                    obj = model.objects.order_by("-pk").first()
                    if obj is not None:
                        fields = {f.name: f for f in model._meta.concrete_fields}
                        _deny = {"id", "status", "password_hash", "plain_password",
                                 "decided_by", "decided_at", "confirmed_by", "confirmed_at",
                                 "approved_by", "created_by", "is_locked"}
                        for k, v in data.items():
                            base = k[:-3] if k.endswith("_id") else k
                            if base in _deny: continue
                            if k in fields:
                                # FK ids must land on <field>_id, not the
                                # relation attribute (PUT /targets/ 422'd
                                # with a raw "Cannot assign" error).
                                if fields[k].is_relation and not isinstance(v, fields[k].related_model):
                                    setattr(obj, f"{k}_id", v)
                                else:
                                    setattr(obj, k, v)
                            elif k.endswith("_id") and base in fields: setattr(obj, k, v)
                        obj.full_clean(exclude=[f.name for f in model._meta.concrete_fields if f.auto_created])
                        obj.save(); _notify_create(ep, data, user, role, obj)
                        return ok(serialize(obj, role, user=user), 200)
                # Atomic create: record + custody debit/credit commit
                # together; insufficient Available rolls the record
                # back too (no phantom stock, Sarah item 1).
                try:
                    with transaction.atomic():
                        obj = create_bound(model, data, user)
                        from .stage2 import post_create
                        post_create(ep, obj, data, user, role)
                        if ep["resource"] == "warehouse-deliveries":
                            # Freeze MD warehouse price (2026-12-30).
                            from .changes_20261230 import \
                                snapshot_delivery_price
                            snapshot_delivery_price(obj)
                            obj.save(update_fields=[
                                "unit_price", "price_set_at"])
                        if ep["resource"] == "expenses":
                            # Only MD records expenses: complete on
                            # record ("approved" is the stored
                            # complete value), no approval step.
                            from django.utils import timezone as _tzx
                            obj.status = "approved"
                            obj.decided_by_id = user.pk
                            obj.decided_at = _tzx.now()
                            obj.save(update_fields=[
                                "status", "decided_by", "decided_at"])
                        if ep["resource"] == "direct-sales":
                            from .custody import debit_direct_sale_goods
                            debit_direct_sale_goods(obj)
                except E.ApiError as e:
                    return err(e.status, e.code, e.message, e.fields)
                _notify_create(ep, data, user, role, obj)
                out = serialize(obj, role, user=user)
                if ep["resource"] == "reported-sales":
                    from .target_rewards import check_target_hits
                    from .custody import money_in_hand, money_str
                    hits = check_target_hits(user.pk, obj.date)
                    out["money_in_hand"] = money_str(
                        money_in_hand(user, role))
                    out["expected_total"] = data.get("_expected_total") \
                        or out.get("total")
                    out["customer_name"] = obj.buyer
                    out["customer_phone"] = obj.customer_phone
                    out["target_hit"] = bool(hits)
                    if hits:
                        out["target_ids_hit"] = [t.pk for t in hits]
                if ep["resource"] == "targets":
                    from .target_rewards import target_out
                    out = target_out(obj, role)
                if ep["resource"] == "distributions":
                    from .team_sales import member_out
                    _person = apps.get_model(
                        "sales.SalesPerson").objects.filter(
                        pk=obj.sales_person_id).first()
                    out["price_channel"] = "sales_manager"
                    out["commission_channel"] = "sales_team"
                    if _person is not None:
                        out["member"] = member_out(_person)
                        out["goods_in_hand"] = out["member"]["goods_in_hand"]
                if ep["resource"] == "money-handovers":
                    out["source"] = obj.source
                    out["source_balance"] = None
                    if role == "gm":
                        from .balances import gm_money_pools
                        _pools = gm_money_pools(user)
                        out["money_sources"] = _pools
                        out["direct_sales_balance"] = \
                            _pools["direct_sales"]["available"]
                        out["sales_manager_money_balance"] = \
                            _pools["sales_manager_money"]["available"]
                        if obj.source in _pools:
                            out["source_balance"] = \
                                _pools[obj.source]["available"]
                if ep["resource"] == "prices":
                    out["price_channel"] = obj.channel
                if ep["resource"] == "direct-sales":
                    out["amount_paid"] = data.get("_amount_paid")
                    out["expected_total"] = data.get("_expected_total") \
                        or out.get("total_sale_value")
                    out["customer_name"] = obj.buyer_name
                    out["payment_method"] = data.get("_payment_method") or None
                    out["status"] = "completed"
                    out["status_label"] = "Completed"
                    out["viewer_status"] = "completed"
                    out["payment_status"] = ("full" if obj.payment_type == "full"
                                             else "partial")
                    out["payment_status_label"] = (
                        "Full" if obj.payment_type == "full"
                        else "Partial")
                    out["outstanding_balance"] = format(
                        obj.balance or 0, ".2f")
                    out["payment_method_label"] = (
                        out["payment_method"] or "").title() or None
                    out["material_label"] = (obj.material_type or "").title()
                    out["price_locked"] = True
                return ok(out, 201 if method == "POST" else 200)
            except ValidationError as e:
                return err(422, "validation_failed", "Check the fields.", dict(getattr(e, "message_dict", {}) or {"detail": e.messages}))
            except (IntegrityError, ValueError, TypeError) as e:
                return err(422, "validation_failed", _plain_error(e))
        rec = make_generic(ep, data, user, role, status=data.get("status", "recorded"))
        _notify_create(ep, data, user, role, rec)
        return ok(serialize(rec, role, user=user), 201 if method == "POST" else 200)

    if kind == "action":
        action = ep["path"].rstrip("/").split("/")[-1]
        # Integration aliases: app reverse-reject = reverse-acceptance;
        # app PATCH detail = pre-acceptance sender edit.
        if action == "reverse-reject":
            action = "reverse"
        elif action == "{id}" and method == "PATCH" and ep["resource"] in (
                "production-handovers", "finished-handovers",
                "sales-handovers", "direct-sales-issues",
                "money-handovers", "warehouse-deliveries"):
            action = "edit"
        if action == "confirm-return" and ep["resource"] in (
                "production-handovers", "finished-handovers",
                "sales-handovers", "direct-sales-issues",
                "money-handovers"):
            return _confirm_return(ep, pid, data, user, role)
        # Reject/return dispute (Sarah 2026-12-30): reject/return and
        # the legacy sales dispute all enter the same flow; sender
        # Against the return -> MD Send to GM -> GM Settle.
        if ep["resource"] in (
                "production-handovers", "finished-handovers",
                "sales-handovers", "direct-sales-issues",
                "money-handovers") and action in (
                "reject", "return", "dispute", "against-return",
                "send-to-gm", "refer-to-gm", "settle"):
            from .handover_ops import (against_return, refer_to_gm,
                                       reject_handover, settle_dispute)
            _fn = {"reject": reject_handover, "return": reject_handover,
                   "dispute": reject_handover,
                   "against-return": against_return,
                   "send-to-gm": refer_to_gm,
                   "refer-to-gm": refer_to_gm,
                   "settle": settle_dispute}[action]
            try:
                _obj = _fn(ep["resource"], pid, data, user, role)
            except E.ApiError as e:
                return err(e.status, e.code, e.message, e.fields)
            _rec = make_generic(ep, {**data, "action": action,
                                     "parent_id": pid}, user, role,
                                parent_id=pid, status=_obj.status)
            out = serialize(_obj, role, user=user)
            out["event_id"] = _rec.id; out["locked"] = True
            if getattr(_obj, "_idempotent", False):
                out["idempotent"] = True
            return ok(out, 200)
        if action == "decision" and ep["resource"] == "stock-adjustments":
            # No-acceptance adjustment (Sarah items 25-32): MD
            # approval actually moves stock, never below zero.
            if role != "md":
                return err(403, "forbidden_role",
                           "Only the MD decides stock adjustments.")
            _rec = ApiRecord.objects.filter(
                kind="stock-adjustments", pk=pid).first() \
                if str(pid).isdigit() else None
            if _rec is None:
                return err(404, "not_found", "Adjustment not found.")
            _decision = str(data.get("decision") or "").lower()
            if _decision not in ("approve", "approved", "reject",
                                 "rejected"):
                return err(422, "validation_failed", "Check the fields.",
                           {"decision": ["Use approve or reject."]})
            if _rec.status in ("approved", "applied", "rejected"):
                out = serialize(_rec, role, user=user)
                out["idempotent"] = True
                return ok(out, 200)
            _payload = dict(_rec.payload or {})
            if _decision.startswith("approve"):
                _material = str(_payload.get("material")
                                or _payload.get("material_type")
                                or "").lower()
                try:
                    _delta = int(_payload.get("adjustment_packs")
                                 or _payload.get("packs") or 0)
                except (TypeError, ValueError):
                    _delta = 0
                if _material not in ("maize", "wheat") or _delta == 0:
                    return err(422, "validation_failed",
                               "Check the fields.",
                               {"adjustment_packs": [
                                   "Enter the adjustment packs."]})
                _Store = apps.get_model("bag_stock.FinishedStoreStock")
                try:
                    from decimal import Decimal as _Dec
                    _size = _Dec(str(_payload.get("pack_size_kg")
                                     or _payload.get("pack_size")
                                     or "10"))
                    if _size <= 0:
                        _size = _Dec("10")
                except Exception:
                    from decimal import Decimal as _Dec
                    _size = _Dec("10")
                with transaction.atomic():
                    _row, _ = _Store.objects.select_for_update() \
                        .get_or_create(material=_material,
                                       pack_size_kg=_size)
                    if _row.packs + _delta < 0:
                        return err(422, "insufficient_balance",
                                   "Adjustment would make stock negative.",
                                   {"held": [str(_row.packs)],
                                    "requested": [str(-_delta)]})
                    _old_packs = _row.packs
                    _row.packs += _delta
                    _row.save(update_fields=["packs"])
                    _payload.update({
                        "applied": True, "old_packs": _old_packs,
                        "new_packs": _row.packs,
                        "decided_by": user.pk,
                        "decided_by_name": (getattr(user, "full_name", "") or user.username)})
                    _rec.payload = _payload
                    _rec.status = "approved"
                    _rec.save(update_fields=["payload", "status"])
            else:
                _payload.update({"decided_by": user.pk})
                _rec.payload = _payload
                _rec.status = "rejected"
                _rec.save(update_fields=["payload", "status"])
            _requester = A.user_model().objects.filter(
                pk=_rec.owner_id).first()
            _notify("stock_adjustment_decided", actor=user, sender=user,
                    receiver=_requester,
                    extra_users=(_requester,) if _requester else (),
                    reference=f"api:stock_adjustments:{_rec.pk}",
                    dedupe_suffix=f"decided:{_rec.status}",
                    payload={**_payload, "record_id": _rec.pk,
                             "decision": _rec.status})
            return ok(serialize(_rec, role, user=user), 200)
        # Sarah 2026-12-29 handover operations: one atomic path for
        # part-accept/shortage, pre-accept edit, reverse-acceptance.
        from .handover_ops import GOODS as _GOODS
        if action in ("edit", "reverse", "reverse-acceptance") and \
                ep["resource"] in list(_GOODS) + ["money-handovers"]:
            from .handover_ops import edit_pending, reverse_acceptance
            try:
                if action == "edit":
                    _obj = edit_pending(ep["resource"], pid, data,
                                        user, role)
                else:
                    _obj = reverse_acceptance(ep["resource"], pid, data,
                                              user, role)
            except E.ApiError as e:
                return err(e.status, e.code, e.message, e.fields)
            _rec = make_generic(ep, {**data, "action": action,
                                     "parent_id": pid}, user, role,
                                parent_id=pid, status=_obj.status)
            out = serialize(_obj, role, user=user)
            out["event_id"] = _rec.id; out["locked"] = True
            _rr = getattr(_obj, "_reverse_request", None)
            if _rr is not None:
                out["reverse_request_id"] = _rr.pk
                out["reverse_status"] = "waiting_for_md"
                out["status_label"] = "Reverse waiting for MD"
                out["message"] = ("Reverse request sent. Nothing moves "
                                  "until the Managing Director approves.")
            return ok(out, 200)
        if (action == "accept" and ep["resource"] in _GOODS) or \
                (action == "verify"
                 and ep["resource"] == "warehouse-deliveries"
                 and str(data.get("decision") or "").lower() not in
                 ("rejected", "reject", "not_verified")) or \
                (action == "receipts"
                 and ep["resource"] == "finished-handovers"):
            from .handover_ops import accept_goods
            _pm0, _parent0 = parent_obj(ep, pid)
            if _parent0 is not None and _parent0.status in (
                    "accepted", "received") and action == "accept" \
                    and not any(data.get(k) not in (None, "") for k in (
                        "received_qty", "received_packs", "quantity",
                        "packs", "bags")):
                out = serialize(_parent0, role, user=user)
                out["idempotent"] = True; out["locked"] = True
                return ok(out, 200)
            try:
                _obj = accept_goods(ep["resource"], pid, data, user, role)
            except E.ApiError as e:
                return err(e.status, e.code, e.message, e.fields)
            if action == "receipts":
                _qty_in = next((data[k] for k in (
                    "packs", "received_packs", "received_qty", "quantity")
                    if data.get(k) not in (None, "")), None)
                if _qty_in is not None and int(_qty_in) > 0:
                    _Receipt = apps.get_model(
                        "bag_stock.FinishedPartialReceipt")
                    _Receipt.objects.create(
                        handover_id=_obj.pk, packs=int(_qty_in),
                        is_final=_obj.status in (
                            "accepted", "closed_with_shortage",
                            "shortage_waiting_md"),
                        recorded_by_id=user.pk)
            _rec = make_generic(ep, {**data, "action": action,
                                     "parent_id": pid}, user, role,
                                parent_id=pid, status=_obj.status)
            _notify_action(ep, action, data, user, role, pid, _parent0,
                           created=_rec)
            out = serialize(_obj, role, user=user)
            out["event_id"] = _rec.id; out["locked"] = True
            return ok(out, 201 if action == "receipts" else 200)
        if ep["resource"] == "warehouse-deliveries" and action == "verify" and \
                str(data.get("decision") or "").lower() in ("rejected", "reject", "not_verified"):
            return err(422, "validation_failed",
                       "Reject this delivery with a reason instead.",
                       {"decision": ["Write the reason for rejecting."]})
        _pm, _parent_before = parent_obj(ep, pid)
        if _parent_before is None and str(pid).isdigit():
            _parent_before = ApiRecord.objects.filter(kind=ep["resource"], pk=pid).first()
        if action == "resolve" and ep["resource"] in (
                "production-handovers", "finished-handovers",
                "sales-handovers", "direct-sales-issues",
                "money-handovers", "handovers"):
            return _resolve_dispute(ep, pid, data, user, role,
                                    _parent_before)
        # Idempotent actions: a queued/retried accept/reject/verify
        # whose desired end state already happened is success, not a
        # Needs-attention conflict, and custody never moves twice.
        if _parent_before is not None and hasattr(_parent_before, "status"):
            _desired = {
                "accept": {"accepted", "received", "confirmed", "delivered"},
                "verify": {"verified", "delivered", "confirmed", "accepted"},
                "reject": {"rejected", "returned", "returned_confirmed"},
                "return": {"returned", "rejected", "returned_confirmed"},
                "resolve": {"resolved"},
                "confirm": {"confirmed", "accepted", "received"},
            }.get(action, set())
            if str(_parent_before.status).lower() in _desired:
                _out = serialize(_parent_before, role, user=user)
                _out["idempotent"] = True; _out["locked"] = True
                return ok(_out, 200)
        if ep["resource"] == "distributions" and action == "results" \
                and str(data.get("qty_sold")) in ("0", "0.0"):
            data.pop("qty_sold", None)  # returns-only result is valid
        try:
            enforce_write(ep, data, user, role)
            from .stage2 import validate_positive as _vp
            _vp(data)
            if ep["resource"] == "cleaning-jobs" and action == "returns":
                _rt = str(data.get("return_type") or data.get("type") or "").strip().lower()
                if _rt in ("final", "partial"):
                    data["is_final"] = _rt == "final"
                elif isinstance(data.get("is_final"), str) and \
                        data["is_final"].strip().lower() in (
                            "true", "1", "yes", "final",
                            "false", "0", "no", "partial"):
                    data["is_final"] = data["is_final"].strip().lower() in ("true", "1", "yes", "final")
                if not data.get("reason") and data.get("note"):
                    data["reason"] = data["note"]
                from .stage2 import check_cleaning_return
                _jm, _job = parent_obj(ep, pid)
                if _job is None:
                    raise E.ApiError(404, "not_found", "Cleaning job not found.")
                check_cleaning_return(_job, data)
                if _rt not in ("final", "partial") and \
                        not isinstance(data.get("is_final"), bool):
                    raise E.ApiError(
                        422, "validation_failed", "Check the fields.",
                        {"return_type": [
                            "Say whether this return is partial or final."]})
            if ep["resource"] == "distributions" and action == "results":
                from .stage2 import check_team_result
                _dm, _dist = parent_obj(ep, pid) if False else (None, None)
                _Dist = apps.get_model("sales.SalesDistributionRecord")
                _dist = _Dist.objects.filter(pk=pid).first() \
                    if str(pid).isdigit() else None
                if _dist is None:
                    raise E.ApiError(404, "not_found", "Distribution not found.")
                check_team_result(_dist, data)
                # Member/material come from the distribution, price and
                # commission from the SM config (owner 2026-12-27):
                # promoter/driver figures from the client are ignored.
                data["sales_person_id"] = _dist.sales_person_id
                data["material_type"] = _dist.material_type
                data.setdefault("qty_sold", 0)
                data.setdefault("qty_returned", 0)
                _stamp_err = _stamp_team_pricing(
                    data, _dist.material_type,
                    require_price=bool(int(data.get("qty_sold") or 0))
                    and not (_dist.unit_price or 0),
                    user=user)
                # Price + commission frozen from goods-given time.
                if _dist.unit_price:
                    data["unit_price"] = str(_dist.unit_price)
                    data["unit_price_piece"] = str(
                        (_dist.unit_price / 10).quantize(
                            __import__("decimal").Decimal("0.01")))
                    data["commission_pct"] = str(_dist.commission_pct or 0)
                if _stamp_err is not None:
                    return _stamp_err
                from decimal import Decimal as _D2
                _gross = _D2(str(data.get("unit_price") or 0)) \
                    * int(data.get("qty_sold") or 0)
                _expected = _gross - (_gross * _D2(
                    str(data.get("commission_pct") or 0))
                    / _D2("100")).quantize(_D2("0.01"))
                _pay = str(data.get("payment_status")
                           or data.get("payment_type") or "").lower()
                _amt = next((data[n] for n in (
                    "amount_received", "money_received", "amount_paid")
                    if data.get(n) not in (None, "")), None)
                if _amt is not None and data.get("amount_returned") is None:
                    data["amount_returned"] = _amt
                if _pay == "full":
                    if data.get("amount_returned") is not None and _D2(
                            str(data["amount_returned"])) != _expected:
                        raise E.ApiError(
                            422, "validation_failed",
                            "This is partial, not full.",
                            {"payment_status": ["This is partial, not full."]})
                    data["amount_returned"] = str(_expected)
                elif _pay in ("partial", "part") and data.get(
                        "amount_returned") is not None and _expected > 0 and _D2(
                        str(data["amount_returned"])) == _expected:
                    raise E.ApiError(
                        422, "validation_failed",
                        "This is full, not partial.",
                        {"payment_status": ["This is full, not partial."]})
                elif _pay in ("partial", "part") \
                        and data.get("amount_returned") is None:
                    raise E.ApiError(
                        422, "validation_failed", "Check the fields.",
                        {"amount_received": [
                            "Enter the money received for a partial "
                            "payment."]})
                elif _pay not in ("full", "partial", "part") and \
                        _expected > 0 and \
                        data.get("amount_returned") is None:
                    raise E.ApiError(
                        422, "validation_failed", "Check the fields.",
                        {"payment_status": [
                            "Say whether payment is full or partial."]})
                elif _pay and _pay not in ("full", "partial", "part"):
                    raise E.ApiError(
                        422, "validation_failed", "Check the fields.",
                        {"payment_status": ["Choose full or partial."]})
                if data.get("amount_returned") is not None and _D2(
                        str(data["amount_returned"])) > _expected:
                    raise E.ApiError(
                        422, "payment_exceeds_company_due",
                        "Money received cannot be more than the company "
                        "amount due after commission.",
                        {"amount_received": [
                            f"Company due is {_expected:.2f}."]})
            if action in ("accept","dispute","verify","resolve") and ep["resource"] not in ("staff","notifications"):
                _m,_o = parent_obj(ep, pid)
                if _m is not None and _o is None: raise E.ApiError(404,"not_found","Record not found.")
                require_signing(data, user, role, request)
            if ep["resource"] not in ("staff", "notifications"):
                enforce_action(ep, data, user, role, pid, action)
        except E.ApiError as e:
            if e.code in ("credit_limit_exceeded", "credit_override_forbidden"):
                _notify_credit_blocked(ep, data, user, role)
            return err(e.status, e.code, e.message, e.fields)
        if ep["resource"] == "staff":
            return staff_action(pid, action, data, role, actor=user)
        parent_model_label = ep["model"]
        # parent-model actions update the parent (done in enforce_action); never duplicate it
        if ep["resource"] in PARENT_MODELS and parent_model_label == PARENT_MODELS[ep["resource"]]:
            _, parent = parent_obj(ep, pid)
            if parent is None: return err(404, "not_found", "Record not found.")
            rec = make_generic(ep, {**data, "action": action, "parent_id": pid}, user, role,
                               parent_id=pid, status=getattr(parent, "status", action))
            if ep["resource"] == "warehouse-deliveries" and action == "verify":
                from django.utils import timezone as _tz2
                parent.confirmed_at = _tz2.now()
                parent.confirmed_by_name = getattr(user, "full_name", "") or ""
                if data.get("note") or data.get("confirm_note"):
                    parent.confirm_note = str(data.get("note") or data.get("confirm_note"))
                parent.save(update_fields=["confirmed_at", "confirmed_by_name", "confirm_note"])
                # Goods leave finished-store stock only on confirmation.
                if getattr(_parent_before, "status", None) == "pending":
                    from .custody import accept_warehouse_delivery
                    accept_warehouse_delivery(parent)
            # Owner 2026-12-26: custody moves sender -> receiver exactly
            # once, on receiver accept. Reject/return moves nothing.
            if action == "accept" and ep["resource"] == "production-handovers":
                from .custody import accept_production_handover
                accept_production_handover(parent)
            elif action == "accept" and ep["resource"] == "finished-handovers":
                from .custody import accept_finished_handover
                _already = getattr(_parent_before, "received_packs", 0) or 0
                _move = max(0, (parent.received_packs or 0) - _already)
                if _move:
                    accept_finished_handover(parent, _move)
                if (parent.received_packs or 0) < parent.packs:
                    parent.status = "partial"
                    parent.save(update_fields=["status", "received_packs"])
            elif action == "accept" and ep["resource"] in (
                    "sales-handovers", "direct-sales-issues"):
                from .custody import accept_sales_handover
                accept_sales_handover(parent)
            _notify_action(ep, action, data, user, role, pid, parent, created=rec)
            out = serialize(parent, role, user=user); out["event_id"] = rec.id; out["locked"] = True
            return ok(out, 200)
        if model is not None:
            # Receipts are the receiver accepting: only the named
            # receiver records them, and never beyond what was sent.
            if action == "receipts" and ep["resource"] in (
                    "finished-handovers", "money-handovers") \
                    and _parent_before is not None \
                    and getattr(_parent_before, "recipient_id", None) != user.pk:
                return err(403, "wrong_receiver",
                           "Only the named receiver can accept this handover.")
            if action == "receipts" and ep["resource"] == "finished-handovers" \
                    and _parent_before is not None:
                if _parent_before.status not in ("pending", "partial", "disputed"):
                    return err(409, "invalid_transition",
                               f"This handover is already {_parent_before.status}.",
                               {"current_status": [_parent_before.status]})
                try:
                    _packs_in = int(data.get("packs", data.get(
                        "received_packs", data.get("received_qty"))))
                except (TypeError, ValueError):
                    _packs_in = None
                if _packs_in is not None and \
                        (_parent_before.received_packs or 0) + _packs_in \
                        > _parent_before.packs:
                    return err(422, "partial_exceeds_sent",
                               "Received packs are more than what was sent.",
                               {"packs": ["More than the packs sent."]})
            if ep["resource"] == "direct-sales" and action == "payments" \
                    and _parent_before is not None:
                from decimal import Decimal as _D
                try: _amt = _D(str(data.get("amount")))
                except Exception: _amt = None
                if _amt is not None and _amt > _D(str(_parent_before.balance or 0)):
                    return err(422, "payment_exceeds_balance",
                               "Payment is more than the customer owes.",
                               {"amount": ["More than the balance owing."]})
            # money receipt cap against real amount (G10)
            if ep["resource"] == "money-handovers" and action == "receipts" and _parent_before is not None:
                from .handover_ops import guard_active_dispute as _gad
                try:
                    _gad(_parent_before)
                except E.ApiError as e:
                    return err(e.status, e.code, e.message, e.fields)
                from .gaps import money_received_total
                from decimal import Decimal as _D
                from .handover_ops import (shortage_confirmed as _sc2,
                                           validate_entry as _ve)
                if _sc2(data):
                    return err(422, "validation_failed",
                               "Shortage closure is for goods, not money.",
                               {"shortage_confirmed": [
                                   "Money cannot be closed with shortage."]})
                try: _amt = _D(str(data.get("amount")))
                except Exception: _amt = None
                if _amt is not None:
                    _remaining = _D(str(_parent_before.amount)) \
                        - money_received_total(pid)
                    try:
                        _ve(_remaining, _amt, data, goods=False,
                            field="amount")
                    except E.ApiError as e:
                        return err(e.status, e.code, e.message, e.fields)
            try:
                with transaction.atomic():
                    obj = create_bound(model, data, user, parent_id=pid)
                    if ep["resource"] == "distributions" and action == "results":
                        from .stage2 import post_team_result
                        _Dist = apps.get_model("sales.SalesDistributionRecord")
                        post_team_result(
                            _Dist.objects.filter(pk=pid).first(), obj, user)
                    _after_action(ep, action, data, user, role, pid, obj)
                _notify_action(ep, action, data, user, role, pid, _parent_before, created=obj)
                out = serialize(obj, role, user=user)
                if ep["resource"] == "distributions" and action == "results":
                    from .custody import money_in_hand, money_str
                    from .team_sales import member_out
                    out["price_channel"] = "sales_manager"
                    out["commission_channel"] = "sales_team"
                    out["company_due"] = money_str(obj.net_due_to_company)
                    out["expected_company_amount"] = out["company_due"]
                    out["amount_received"] = money_str(obj.amount_returned)
                    out["payment_status"] = (
                        "full" if obj.amount_returned
                        >= obj.net_due_to_company else "partial")
                    out["money_in_hand"] = money_str(
                        money_in_hand(user, role))
                    out["sales_balance"] = out["money_in_hand"]
                    _person = apps.get_model(
                        "sales.SalesPerson").objects.filter(
                        pk=obj.sales_person_id).first()
                    if _person is not None:
                        out["member"] = member_out(_person)
                        out["goods_in_hand"] = out["member"]["goods_in_hand"]
                if ep["resource"] == "money-handovers" and action == "receipts":
                    _pm2, _parent2 = parent_obj(ep, pid)
                    if _parent2 is not None:
                        from .gaps import money_received_total
                        out["handover_status"] = _parent2.status
                        out["received_total"] = format(money_received_total(pid).quantize(__import__("decimal").Decimal("0.01")), "f")
                        out["expected_amount"] = (format(_parent2.expected_amount, "f")
                                                  if _parent2.expected_amount is not None else None)
                        out["variance_amount"] = (format(_parent2.variance_amount, "f")
                                                  if _parent2.variance_amount is not None else None)
                        out["confirmation_flag"] = _parent2.confirmation_flag
                return ok(out, 201)
            except E.ApiError as e:
                return err(e.status, e.code, e.message, e.fields)
            except ValidationError as e:
                return err(422, "validation_failed", "Check the fields.", dict(getattr(e, "message_dict", {}) or {"detail": e.messages}))
            except (IntegrityError, ValueError, TypeError) as e:
                return err(422, "validation_failed", _plain_error(e))
        status = data.get("decision") or STATUS_BY_ACTION.get(action, action)
        rec = make_generic(ep, {**data, "action": action, "parent_id": pid}, user, role,
                           parent_id=pid, status=status)
        _notify_action(ep, action, data, user, role, pid, _parent_before, created=rec)
        out = serialize(rec, role, user=user); out["locked"] = True
        return ok(out, 201)
    return err(404, "not_found", "Not found.")


def _md_temporary_password(data, username):
    """Return (password, error_response). The MD creates the temporary
    password (owner decision 2026-12-24): the server never generates a
    random one that is hard for a human to hold and type. Accepts
    `password`, `temporary_password`, or `temp_password` from the app."""
    pw = data.get("password") or data.get("temporary_password") or data.get("temp_password") or ""
    if not pw:
        return None, err(422, "validation_failed",
                         "Set a temporary password for this staff member.",
                         {"password": ["Required. The MD creates the temporary password."]})
    if len(pw) < 10 or pw.isdigit() or (username and username.lower() in pw.lower()):
        return None, err(422, "weak_password",
                         "Temporary password needs at least 10 characters, "
                         "must not be only numbers, and must not contain the username.",
                         {"password": ["Too weak."]})
    return pw, None


def create_staff(data, user, role):
    """Add staff (owner 2026-12-27): dropdown offers vacant permanent
    roles only and never MD. No raw/finished store selection -- the
    chosen role derives it. No role (all occupied / none chosen)
    creates unassigned staff who can later cover or be assigned.
    """
    if not data.get("username"):
        return err(422, "validation_failed", "username is required.",
                   {"username": ["Required."]})
    User = A.user_model()
    if User.objects.filter(username=data["username"]).exists():
        return err(409, "username_taken", "Username already exists.")
    from .role_management import (normalize_role as _norm_role,
                                  current_holder as _holder,
                                  sync_existing_assignments as _sync_roles,
                                  legacy_for as _legacy_for)
    raw_role = str(data.get("role") or data.get("assigned_role")
                   or data.get("role_code") or data.get("role_title")
                   or "").strip().lower()
    if raw_role.replace("-", "_").replace(" ", "_") in (
            "", "unassigned", "none", "no_role", "select", "null"):
        _api_role = None
    else:
        # Canonical dropdown values; legacy store_officer without a
        # store choice is ambiguous and no longer accepted here.
        if raw_role == "store_officer":
            return err(422, "validation_failed",
                       "Choose Procurement Officer or Finished Goods "
                       "Store Officer.",
                       {"role": ["Choose the exact store role."]})
        _api_role = _norm_role(raw_role)
        if not _api_role:
            return err(422, "validation_failed", "Unknown role.",
                       {"role": ["Unknown role."]})
        if _api_role == "md":
            return err(422, "md_not_assignable",
                       "MD cannot be assigned from Add Staff.",
                       {"role": ["MD is never in this list."]})
        _sync_roles(user)
        _existing, _conflicts = _holder(_api_role)
        if _conflicts:
            return err(409, "role_conflict",
                       "This role has more than one holder. Resolve it "
                       "in role management first.")
        if _existing is not None:
            return err(409, "role_occupied",
                       "This role already has a holder. Only vacant "
                       "roles can be assigned here.",
                       {"role": ["Role occupied."]})
    temp, _pw_err = _md_temporary_password(data, data["username"])
    if _pw_err is not None:
        return _pw_err
    kwargs = {"username": data["username"]}
    fields = {f.name for f in User._meta.concrete_fields}
    for k in ("full_name", "sales_user_type", "notes", "email", "first_name"):
        if k in data and k in fields:
            kwargs[k] = data[k]
    if _api_role:
        legacy_role, store_type = _legacy_for(_api_role)
        kwargs["role"] = legacy_role
        if store_type and "store_type" in fields:
            kwargs["store_type"] = store_type
    else:
        kwargs["role"] = "unassigned"
    u = User(**kwargs); u.set_password(temp)
    if hasattr(u, "must_change_password"):
        u.must_change_password = True
    u.save()
    if _api_role:
        from .role_management import _start_assignment
        _start_assignment(_api_role, u, user, "Assigned on staff creation")
    _notify("staff_changed", actor=user, sender=user, receiver=u,
            extra_users=(u,), reference=f"api:staff:{u.pk}",
            dedupe_suffix="registered",
            payload={"resource": "staff", "record_id": u.pk,
                     "action": "registered", "username": u.username,
                     "role": _api_role or "unassigned"})
    out = A.public_user(u)
    out["must_change_password"] = True
    out["assigned_role"] = _api_role
    out["vacant_role_assigned"] = bool(_api_role)
    return ok(out, 201)

def staff_action(pid, action, data, role, actor=None):
    from django.utils import timezone as _tz
    u = A.user_model().objects.filter(pk=pid).first()
    if not u: return err(404, "not_found", "Staff member not found.")
    if action == "{id}":
        # Edit existing staff / MD assigns a role directly
        # (Sarah 2027-01-01): exact names and codes, vacant only,
        # never MD, no count-to-GM step. A holder moving roles or
        # losing a role stays on the counted swap/removal path.
        data = data or {}
        if data.get("full_name"):
            u.full_name = str(data["full_name"])[:200]
            u.save(update_fields=["full_name"])
        raw_role = data.get("role", data.get("assigned_role",
                                             data.get("role_title")))
        if raw_role is None:
            return ok(A.public_user(u))
        from .role_management import (normalize_role as _norm,
                                      holder_role as _held,
                                      current_holder as _holder,
                                      sync_existing_assignments as _sync,
                                      _start_assignment, _set_user_role)
        squashed = str(raw_role).strip().lower().replace(
            "-", "_").replace(" ", "_")
        current = _held(u)
        if squashed in ("", "unassigned", "none", "no_role",
                        "select", "null"):
            if current:
                return err(409, "role_change_required",
                           "Remove this role holder through a "
                           "counted role change.")
            return ok(A.public_user(u))
        api_role = _norm(raw_role, data.get("store_type"))
        if not api_role:
            return err(422, "validation_failed", "Unknown role.",
                       {"role": ["Unknown role."]})
        if api_role == "md":
            return err(422, "md_not_assignable",
                       "MD cannot be assigned here.",
                       {"role": ["MD is never in this list."]})
        if current == api_role:
            return ok(A.public_user(u))
        if current:
            return err(409, "staff_has_role",
                       "This staff member already holds another "
                       "role. Use change or swap.")
        _sync(actor)
        existing, conflicts = _holder(api_role)
        if conflicts:
            return err(409, "role_conflict",
                       "This role has more than one holder. "
                       "Resolve it in role management first.")
        if existing is not None:
            return err(409, "role_occupied",
                       "This role already has a holder. Only "
                       "vacant roles can be assigned directly.",
                       {"role": ["Role occupied."]})
        _start_assignment(api_role, u, actor,
                          "Assigned directly by MD")
        _set_user_role(u, api_role)
        if u.status != "active":
            u.status = "active"
            u.save(update_fields=["status"])
        _notify("staff_changed", actor=actor, sender=actor,
                receiver=u, extra_users=(u,), extra_roles=("md",),
                reference=f"api:staff:{u.pk}",
                dedupe_suffix=f"role_assigned:{api_role}",
                payload={"action": "role_assigned",
                         "username": u.username, "role": api_role})
        out = A.public_user(u)
        out["assigned_role"] = api_role
        return ok(out)
    if action == "reset-password":
        temp, _pw_err = _md_temporary_password(data, u.username)
        if _pw_err is not None:
            return _pw_err
        u.set_password(temp)
        if hasattr(u, "must_change_password"): u.must_change_password = True
        u.save()
        A.revoke_all_refresh(u.pk)
        _deactivate_devices(u.pk)
        _notify("staff_changed", actor=actor, sender=actor, receiver=u,
                extra_users=(u,), extra_roles=("md",),
                reference=f"api:staff:{u.pk}",
                dedupe_suffix=f"password_reset:{_tz.now().isoformat()}",
                payload={"action": "password_reset", "username": u.username,
                         "must_change_password": True})
        return ok({**A.public_user(u), "must_change_password": True})
    if action in ("dismiss", "suspend"):
        from .role_management import holder_role as _holder_role
        if _holder_role(u):
            return err(409, "role_change_required",
                       "This staff member holds a permanent role. "
                       "Suspend/remove them through a counted role "
                       "change so stock and money are counted first.")
    if action in ("suspend", "dismiss") and getattr(u, "is_last_active_md", False):
        return err(409, "last_md", "This is the last active MD account. Create another MD first.")
    status = STATUS_BY_ACTION.get(action)
    if status and hasattr(u, "status"):
        u.status = status; u.save(update_fields=["status"])
    elif status and hasattr(u, "is_active"):
        u.is_active = status == "active"; u.save(update_fields=["is_active"])
    if action in ("suspend", "dismiss"):
        A.revoke_all_refresh(u.pk)
        _deactivate_devices(u.pk)
    _notify("staff_changed", actor=actor, sender=actor, receiver=u,
            extra_users=(u,), extra_roles=("md",),
            reference=f"api:staff:{u.pk}",
            dedupe_suffix=f"{action}:{_tz.now().isoformat()}",
            payload={"action": action, "username": u.username,
                     "status": getattr(u, "status", status)})
    return ok(A.public_user(u))


def _close_cleaning_job(user, role, data, pid):
    """G5: close a cleaning job; counts_differ from recorded returns."""
    Job = apps.get_model("bag_stock.CleaningJob")
    job = Job.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if job is None:
        return err(404, "not_found", "Cleaning job not found.")
    if job.status in ("closed", "closed_with_shortage",
                          "shortage_waiting_md"):
        return ok(serialize(job, role))
    from django.db.models import Sum as _Sum
    clean_total = job.returns.aggregate(t=_Sum("clean_bags"))["t"] or 0
    from .handover_ops import shortage_confirmed as _sc
    _short = job.issued_bags - clean_total - (job.shortage_qty or 0)
    if _short > 0 and not _sc(data):
        # Without shortage confirmation the remainder stays open.
        return err(422, "validation_failed", "This is partial, not full.",
                   {"clean_bags": ["This is partial, not full."],
                    "shortage_confirmed": [
                        "Confirm the shortage to close with shortage."]})
    job.counts_differ = bool(clean_total != job.issued_bags)
    if _short > 0:
        # Missing bags leave the cleaning balance for good.
        from .handover_ops import debit as _debit
        from . import enforcement as _E
        try:
            with __import__("django.db", fromlist=["transaction"]).transaction.atomic():
                _debit("bag_stock.BagPosition", "bags", _short,
                       f"cleaning {job.material} bags",
                       material=job.material, location="cleaning")
                job.shortage_qty = (job.shortage_qty or 0) + _short
                job.shortage_reason = str(
                    data.get("shortage_reason") or data.get("reason")
                    or data.get("note") or "")[:500]
                job.shortage_by_id = user.pk
                job.shortage_by_name = getattr(user, "full_name", "") or ""
                from django.utils import timezone as _tz
                job.shortage_at = _tz.now()
                job.status = "shortage_waiting_md"
                job.save()
        except _E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
    else:
        job.status = "closed"
        job.save(update_fields=["status", "counts_differ"])
    if job.counts_differ:
        # Recorded, never blocked. Final shortfall/over is critical:
        # MD only, never GM as well.
        if True:
            _notify("cleaning_count_difference", actor=user,
                    sender=getattr(job, "issued_by", None),
                    receiver=None, extra_roles=("md",),
                    reference=f"api:cleaning-jobs:{job.pk}",
                    dedupe_suffix="count_difference",
                    payload={"resource": "cleaning-jobs", "record_id": job.pk, "cleaner": getattr(job, "cleaner", ""),
                             "material": getattr(job, "material", ""),
                             "material_type": getattr(job, "material", ""),
                             "sent_bags": job.issued_bags,
                             "issued_bags": job.issued_bags,
                             "quantity_sent": job.issued_bags,
                             "total_received": clean_total,
                             "returned_bags": clean_total,
                             "shortfall": max(job.issued_bags - clean_total, 0),
                             "shortfall_bags": max(job.issued_bags - clean_total, 0),
                             "over_received": max(clean_total - job.issued_bags, 0),
                             "over_issued": clean_total > job.issued_bags,
                             "reason": str(data.get("reason") or data.get("note") or "")[:500],
                             "status": job.status,
                             "status_label": ("Shortage: waiting for MD" if job.status == "shortage_waiting_md" else job.status),
                             "shortage_qty": job.shortage_qty or 0,
                             "action_label": "Review"})
    out = serialize(job, role)
    out["clean_bags_total"] = clean_total
    return ok(out)


def _after_action(ep, action, data, user, role, pid, obj):
    """Parent updates the old API skipped (G5/G10/G11)."""
    try:
        if ep["resource"] == "cleaning-jobs" and action == "returns":
            # Owner 2026-12-25: Receive clean bags must move the job out
            # of needs_review. Final return (or clean total reaching the
            # issued count) closes it; a partial receipt marks it
            # received. Clean bags credit the clean store, mirroring
            # bag_stock.services.receive_from_cleaner.
            _m, job = parent_obj(ep, pid)
            if job is not None and job.status != "closed":
                from django.db.models import Sum as _Sum
                clean_now = int(getattr(obj, "clean_bags", 0) or 0)
                if clean_now:
                    from .stage2 import post_cleaning_return
                    post_cleaning_return(job, obj, user)
                clean_total = job.returns.aggregate(
                    t=_Sum("clean_bags"))["t"] or 0
                if data.get("is_final"):
                    _resp = _close_cleaning_job(user, role, data, pid)
                    if _resp.status_code >= 400:
                        raise E.ApiError(
                            _resp.status_code, "validation_failed",
                            "This is partial, not full.",
                            {"clean_bags": ["This is partial, not full."]})
                else:
                    # Owner 2026-12-27: Partial stays In Progress.
                    job.status = "in_progress"
                    job.counts_differ = clean_total > job.issued_bags
                    job.save(update_fields=["status", "counts_differ"])
                    if job.counts_differ:
                        # Over-received is critical: MD only.
                        _notify("cleaning_count_difference", actor=user,
                                sender=getattr(job, "issued_by", None),
                                receiver=None, extra_roles=("md",),
                                reference=f"api:cleaning-jobs:{job.pk}",
                                dedupe_suffix=f"over_received:{clean_total}",
                                payload={"resource": "cleaning-jobs", "record_id": job.pk, "cleaner": job.cleaner,
                                         "material": job.material,
                                         "material_type": job.material,
                                         "sent_bags": job.issued_bags,
                                         "issued_bags": job.issued_bags,
                                         "quantity_sent": job.issued_bags,
                                         "total_received": clean_total,
                                         "returned_bags": clean_total,
                                         "shortfall": 0, "shortfall_bags": 0,
                                         "over_received": clean_total - job.issued_bags,
                                         "over_issued": True,
                                         "reason": str(data.get("reason") or data.get("note") or "")[:500]})
        elif ep["resource"] == "finished-handovers" and action == "receipts":
            _m, parent = parent_obj(ep, pid)
            if parent is not None:
                # receipts child rows are truth even without received_packs S-field
                from django.db.models import Sum as _Sum
                total = parent.__class__.objects.get(pk=pid)  # refresh base
                Receipt = apps.get_model("bag_stock.FinishedPartialReceipt")
                received = Receipt.objects.filter(handover_id=pid).aggregate(t=_Sum("packs"))["t"] or 0
                from .custody import accept_finished_handover
                accept_finished_handover(parent, getattr(obj, "packs", 0) or 0)
                parent.received_packs = min(received, parent.packs) if received else parent.received_packs
                if data.get("is_final"):
                    parent.status = "accepted" if received >= parent.packs else "disputed"
                elif received:
                    parent.status = "partial"
                parent.save(update_fields=["received_packs", "status"])
        elif ep["resource"] == "finished-handovers" and action == "returns":
            _m, parent = parent_obj(ep, pid)
            if parent is not None:
                from django.db.models import Sum as _Sum
                Ret = apps.get_model("bag_stock.FinishedPartialReturn")
                parent.returned_packs = Ret.objects.filter(handover_id=pid).aggregate(t=_Sum("packs"))["t"] or 0
                parent.save(update_fields=["returned_packs"])
        elif ep["resource"] == "money-handovers" and action == "receipts":
            _m, parent = parent_obj(ep, pid)
            if parent is not None:
                from .gaps import money_received_total
                from decimal import Decimal as _D
                received_total = money_received_total(pid)
                if received_total >= _D(str(parent.amount)) and parent.status != "confirmed":
                    from django.utils import timezone as _tz
                    parent.status = "confirmed"; parent.decided_by_id = user.pk
                    parent.decided_at = _tz.now()
                    flag = parent.evaluate_confirmation(received_total)
                    parent.save(update_fields=["status", "reason", "decided_by", "decided_at",
                                               "variance_amount", "confirmation_flag"])
                    if flag == "shortfall":
                        _notify("money_disputed", actor=user,
                                sender=_sender_of(parent), receiver=user,
                                extra_roles=("md",),
                                reference=f"api:money-handovers:{parent.pk}",
                                dedupe_suffix="confirmed_shortfall",
                                payload={"resource": "money-handovers",
                                         "confirmation_flag": "shortfall",
                                         "expected_amount": str(parent.expected_amount),
                                         "received_total": str(received_total)})
        elif ep["resource"] == "direct-sales" and action == "payments":
            _m, parent = parent_obj(ep, pid)
            if parent is not None:
                from decimal import Decimal as _D
                parent.balance = max(_D("0"), _D(str(parent.balance or 0)) - _D(str(obj.amount or 0)))
                if parent.balance == 0:
                    parent.payment_type = "full"
                parent.save(update_fields=["balance", "payment_type"])
    except E.ApiError:
        raise  # stock/entry errors propagate; never phantom stock
    except Exception:
        _log.exception("after-action parent update failed %s %s", ep["resource"], action)
