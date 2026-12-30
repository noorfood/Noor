"""Notification core: event matrix, recipient resolution, dedupe, push.

One entry point for every business event: :func:`notify_event`. Callers name
the event and the people involved (``actor``/``sender``/``receiver``); the
:data:`MATRIX` decides who else must hear about it. Design rules:

* Recipient intent: the *receiver* is told something is waiting for them;
  the *sender* is told the outcome. The MD is told about review / dispute /
  correction / damaged decisions, credit overrides,
  config, staff and merge changes, backup, security, confirmed money and
  other major events. The GM is told about money waiting, warehouse
  verification, cleaning count differences, discrepancies and the daily
  cash reminder. Role events go to the named store/production/sales roles.
  Nobody unrelated is notified.
* ``critical`` events (confirm / review / security / config and the other
  MD-decision events) cannot be switched off by a
  :class:`~api_v1.models.NotificationPreference`; non-critical categories
  can be disabled per user.
* Push text is ALWAYS the generic matrix title/body: no amounts, no names,
  nothing from ``payload`` -- a lock screen must not leak business data.
  The in-app row may carry the caller's title/body and the reference.
  Push ``data`` is only ``{event, reference, screen, deep_link,
  notification_id}``, all strings.
* Dedupe: ``event_key = "<event>:<reference>:<dedupe_suffix>"`` (trimmed to
  200 chars) is unique per user, so replaying the same event creates no
  second row and sends no second push. Repeatable events (reminders,
  test push) must pass a distinct ``dedupe_suffix`` per occurrence.
* Inactive (suspended/dismissed) and missing users are skipped silently.
* Reviewer-decision events (correction requested,
  needs-review, credit override/blocked, merge, warehouse/bran
  confirmation, damaged/discrepancy/cleaning-count decisions) go ONLY to
  the actual reviewer (MD, or GM where the matrix says GM). The sender
  whose record needs the decision is never notified about it -- not via
  ``receiver``, ``extra_users`` or a reviewer role they happen to hold.
  Outcome events (decided/accepted/confirmed/returned/disputed) still
  tell the sender, because then the sender may need to act.
* Unread badge = unread *attention* rows only: suppressed FYI kinds and
  rows already stamped ``read_at`` never count (no phantom badge). See
  :func:`unread_count` / :func:`attention_notifications`.
* Offline catch-up: rows are the source of truth (list ``?since=`` /
  ``?unread=1``); registering a device or logging in re-sends push for
  recent unread attention rows (:func:`resend_unread_push`), generic
  text + deep link only, same ``notification_id`` so the app dedupes.
* Push goes only to the recipient's own *active* devices. Transport is
  injectable (``transport=`` argument, else
  ``settings.NOOR_PUSH_TRANSPORT`` object/callable, else FCM from env --
  see ``sync_push_storage.resolve_push_transport``). Outcomes land on
  ``Notification.push_status``: ``sent|not_configured|no_device|failed``.
  The in-app row exists regardless; polling is the fallback.
"""
import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Device, Notification, NotificationPreference
from .sync_push_storage import PushNotConfigured, resolve_push_transport

_log = logging.getLogger(__name__)

__all__ = [
    "MATRIX", "EVENT_MATRIX", "ROLE_TOKENS", "SUPPRESSED_EVENTS",
    "REVIEWER_DECISION_EVENTS",
    "users_for_role", "notify_event", "notify_user", "notify_roles",
    "register_device", "unregister_device", "deactivate_user_devices",
    "attention_notifications", "unread_notifications", "unread_count",
    "resend_unread_push", "notification_needs_action",
    "needs_action_notifications", "needs_action_count",
    "resolve_decided_notifications", "mark_notification_read",
    "remind_responsible",
    "mark_all_notifications_read",
]

#: Recipient tokens usable in MATRIX entries.
ROLE_TOKENS = ("actor", "sender", "receiver", "md", "gm", "raw_store",
               "production", "finished_store", "sales_manager")


def _e(recipients, critical, category, title, body, screen):
    return {"recipients": list(recipients), "critical": bool(critical),
            "category": category, "title": title, "body": body,
            "screen": screen}


# Titles/bodies are deliberately generic: no amounts, no names, ever.
MATRIX = {
    # -- Handovers: receiver waits, sender hears the outcome ---------------
    "handover_waiting": _e(
        ["receiver"], True, "handover", "Handover waiting",
        "A handover is waiting for your confirmation.", "handover_detail"),
    "handover_edited": _e(
        ["receiver"], True, "handover", "Handover updated",
        "The sender updated a handover waiting for you. "
        "Check the latest figure.", "handover_detail"),
    "handover_accepted": _e(
        ["sender"], False, "handover", "Handover accepted",
        "Your handover was accepted.", "handover_detail"),
    "handover_partial": _e(
        ["sender"], True, "handover", "Handover partly accepted",
        "A handover was only partly accepted and needs review.",
        "handover_detail"),
    "return_confirmed": _e(
        ["receiver"], False, "returns", "Return confirmed",
        "The sender confirmed the returned goods.", "handover_detail"),
    "handover_disputed": _e(
        ["sender", "gm"], True, "handover", "Handover disputed",
        "A handover is disputed and needs a decision.", "handover_detail"),
    "handover_returned": _e(
        ["sender"], True, "handover", "Handover rejected",
        "Your handover was rejected. Confirm the return, or go "
        "against the return.",
        "handover_detail"),
    "money_returned": _e(
        ["sender"], True, "money", "Money rejected",
        "Money you sent was rejected. Confirm the return, or go "
        "against the return.",
        "money_detail"),
    # Reject/return dispute (Sarah 2026-12-30): only the next actor.
    "return_disputed_md": _e(
        ["md"], True, "review", "Against the return",
        "A sender is against a return. Send it to the GM to "
        "reconcile.",
        "handover_detail"),
    "return_dispute_referred_gm": _e(
        ["gm"], True, "review", "Reconcile disputed return",
        "Reconcile this disputed return offline, then Settle it.",
        "handover_detail"),
    "return_dispute_settled": _e(
        ["sender", "receiver"], True, "handover", "Return settled",
        "The General Manager settled the disputed return.",
        "handover_detail"),
    # -- Review / corrections: MD decides, requester hears the outcome -----
    "needs_review": _e(
        ["gm"], True, "review", "Item needs review",
        "An item is waiting for review.", "review_queue"),
    "shortage_waiting_md": _e(
        ["md"], True, "review", "Shortage: waiting for MD",
        "A shortage is waiting for the Managing Director.",
        "handover_detail"),
    "shortage_decided": _e(
        ["receiver"], True, "review", "Shortage decided",
        "The Managing Director decided a shortage.",
        "handover_detail"),
    "correction_requested": _e(
        ["md", "receiver"], True, "review", "Correction requested",
        "A correction was requested and needs a decision.",
        "correction_detail"),
    "correction_decided": _e(
        ["sender"], True, "review", "Correction decided",
        "A correction request was decided.", "correction_detail"),
    "correction_applied": _e(
        ["receiver"], False, "review", "Correction applied",
        "A correction was applied to a record you are part of.",
        "correction_detail"),
    # -- Money: receiver + GM while waiting, sender + MD when confirmed ----
    "money_waiting": _e(
        ["receiver"], True, "money", "Money waiting",
        "Money is waiting for confirmation.", "money_detail"),
    "money_confirmed": _e(
        ["sender"], True, "money", "Money confirmed",
        "Money was confirmed.", "money_detail"),
    "money_disputed": _e(
        ["sender", "md"], True, "money", "Money disputed",
        "Money is disputed and needs a decision.", "money_detail"),
    "direct_sale_recorded": _e(
        ["actor", "gm", "md"], False, "sales",
        "Direct sale recorded", "A direct sale was recorded.",
        "direct_sale_detail"),
    "direct_sale_money_confirmed": _e(
        ["sender"], True, "money",
        "Direct sale money confirmed",
        "Direct sale money was confirmed.", "direct_sale_detail"),
    # Legacy kind only: GM direct sales complete on save, so this is
    # never sent and legacy rows are suppressed/not needs-action.
    "direct_sale_waiting_md": _e(
        ["md"], True, "sales", "Direct sale completed",
        "A direct sale was completed.", "direct_sale_detail"),
    "direct_sale_decided": _e(
        ["sender"], True, "sales", "Direct sale decided",
        "A direct sale was decided.", "direct_sale_detail"),
    "production_review_decided": _e(
        ["sender"], True, "production", "Production record reviewed",
        "A production record was reviewed.", "production"),
    "stock_adjustment_decided": _e(
        ["sender"], True, "stock", "Stock adjustment decided",
        "A stock adjustment was decided.", "stock_adjustment_detail"),
    # -- Warehouse / cleaning ----------------------------------------------
    "warehouse_waiting_verification": _e(
        ["gm"], True, "warehouse", "Warehouse verification waiting",
        "A warehouse record is waiting for verification.",
        "warehouse_verification"),
    "warehouse_verified": _e(
        ["sender"], False, "warehouse", "Warehouse verified",
        "A warehouse record was verified.", "warehouse_verification"),
    "warehouse_not_verified": _e(
        ["sender"], True, "warehouse",
        "Warehouse not verified",
        "A warehouse record was not verified and needs review.",
        "warehouse_verification"),
    "cleaning_return_waiting": _e(
        ["receiver"], True, "cleaning", "Cleaning return waiting",
        "A cleaning return is waiting for your confirmation.",
        "cleaning_detail"),
    "cleaning_count_difference": _e(
        ["gm"], True, "cleaning",
        "Cleaning count difference",
        "A cleaning count difference needs review.", "cleaning_detail"),
    # -- Stock / production --------------------------------------------------
    "bran_event": _e(
        ["receiver", "gm"], False, "stock", "Bran event",
        "A bran movement was recorded.", "stock"),
    "bran_confirm_needed": _e(
        ["gm"], True, "stock", "Bran collection to confirm",
        "A bran collection is waiting for your confirmation.",
        "bran_confirm"),
    "bran_decided": _e(
        ["receiver"], False, "stock", "Bran collection decided",
        "A bran collection was decided.", "bran_confirm"),
    "stock_warning": _e(
        ["receiver", "gm"], False, "stock",
        "Stock warning", "Stock needs attention.", "stock"),
    "production_recorded": _e(
        ["gm", "finished_store"], False, "production",
        "Production recorded", "Production was recorded.", "production"),
    "finished_recorded": _e(
        ["receiver", "gm"], False, "production",
        "Finished goods recorded", "Finished goods were recorded.",
        "finished_goods"),
    "returns_waiting": _e(
        ["receiver"], False, "returns", "Returns waiting",
        "Returns are waiting to be received.", "returns"),
    "damaged_decision_needed": _e(
        ["md", "gm"], True, "returns", "Damaged goods decision needed",
        "Damaged goods are waiting for a decision.", "damaged"),
    # -- Team / targets / commission ----------------------------------------
    "team_event": _e(
        ["actor", "gm", "md"], False, "team", "Team update",
        "There is a team update.", "team"),
    "target_progress": _e(
        ["receiver"], False, "target", "Target progress",
        "Target progress was updated.", "targets"),
    "target_reached": _e(
        ["receiver", "md"], False, "target",
        "Target reached", "A target was reached.", "targets"),
    "commission_statement_ready": _e(
        ["receiver"], False, "commission",
        "Commission statement ready",
        "A commission statement is ready.", "commission"),
    "target_reward_paid": _e(
        ["receiver"], True, "target", "Target reward paid",
        "A target reward was paid.", "targets"),
    "commission_payable": _e(
        ["receiver", "gm", "md"], True, "commission",
        "Commission payable", "Commission is payable.", "commission"),
    # -- Credit / customers ---------------------------------------------------
    "credit_warning": _e(
        ["actor", "gm"], False, "credit", "Credit warning",
        "A credit limit needs attention.", "credit"),
    "credit_blocked": _e(
        ["md"], True, "credit",
        "Credit blocked", "Credit was blocked.", "credit"),
    "credit_override_requested": _e(
        ["md"], True, "credit", "Credit override requested",
        "A credit override was requested and needs a decision.", "credit"),
    "customer_overdue": _e(
        ["receiver"], False, "customer",
        "Customer overdue", "A customer payment is overdue.", "customers"),
    # -- Expenses / cash / discrepancy ---------------------------------------
    # No expense approval/decided events: MD expenses are complete
    # on record, so nobody is asked to decide one.
    "expense_recorded": _e(
        ["md"], False, "expense", "Expense recorded",
        "An expense was recorded.", "expenses"),
    # Procurement incoming: MD sets price per bag in Decisions.
    "procurement_waiting_price": _e(
        ["md"], True, "review", "Procurement waiting for price",
        "New raw material arrived. Set the price per bag for this "
        "procurement in Decisions.", "decisions"),
    "daily_cash_reminder": _e(
        ["gm"], False, "cash", "Daily cash reminder",
        "Please complete the daily cash record.", "daily_cash"),
    "discrepancy": _e(
        ["gm", "md"], True, "discrepancy", "Discrepancy found",
        "A discrepancy needs review.", "discrepancy_detail"),
    # -- Admin / system: MD owns config, staff, merge, backup, security -----
    "config_changed": _e(
        ["md"], True, "config", "Settings changed",
        "A cost, price, commission, target or threshold setting changed.",
        "settings"),
    "staff_changed": _e(
        ["receiver"], True, "staff", "Staff record changed",
        "A staff record changed.", "staff"),
    "merge_suggestion": _e(
        ["md"], True, "review", "Merge suggestion",
        "A possible duplicate record needs review.", "merge_suggestions"),
    "backup_due": _e(
        ["md"], False, "system", "Backup due",
        "A backup is due.", "backup"),
    "backup_result": _e(
        ["md"], False, "system", "Backup result",
        "A backup finished. Check the result.", "backup"),
    "security_alert": _e(
        ["receiver", "md"], True, "security", "Security alert",
        "A security event needs attention.", "security"),
    "ageing_reminder": _e(
        ["actor"], True, "ageing", "Ageing reminder",
        "An old item still needs attention.", "ageing"),
    "ageing_escalation": _e(
        ["actor", "md"], True, "ageing", "Ageing escalation",
        "An old item was escalated and needs a decision.", "ageing"),
    "test_push": _e(
        ["actor"], False, "system", "Test notification",
        "This is a test notification.", "notifications"),
}

EVENT_MATRIX = MATRIX

#: Owner rule (2026-12-26): no team/FYI notifications. Only notify a person
#: when it needs their attention/review or is an important outcome for them.
#: These events are recorded in the app/report summary, never notified.
SUPPRESSED_EVENTS = frozenset({
    "team_event", "production_recorded", "finished_recorded",
    "direct_sale_recorded", "target_progress", "config_changed",
    "commission_statement_ready", "commission_payable", "credit_warning",
    "bran_event", "direct_sale_waiting_md", "direct_sale_decided",
    # Legacy expense approval kinds: expenses are complete on
    # record, so stale rows never show or count.
    "expense_approval_needed", "expense_decided",
})

#: Events where a reviewer (MD, or GM where the matrix says GM) must act
#: on somebody else's record. Only that reviewer is notified: the sender
#: is excluded even if a call site passes them as receiver/extra_user or
#: they hold a reviewer role, and non-reviewer extra_users are dropped
#: on the normal (non-targeted) path. Deliberately NOT here:
#: handover/money disputed + returned + partial (sender must act on the
#: outcome), decided/accepted/confirmed outcomes, waiting handovers
#: (receiver must act), ageing (responsible person must act).
REVIEWER_DECISION_EVENTS = frozenset({
    "needs_review",
    "credit_override_requested", "credit_blocked", "merge_suggestion",
    "warehouse_waiting_verification", "bran_confirm_needed",
    "damaged_decision_needed", "discrepancy",
    "cleaning_count_difference", "shortage_waiting_md",
    "procurement_waiting_price",
})
#: accounts.User.role values that may review/decide the events above.
_REVIEWER_ROLES = ("md", "manager")



#: Waiting/decision notification kinds: once the underlying record is
#: decided (approved/rejected/confirmed/accepted/returned/verified...),
#: the notification no longer needs action, whatever its read state.
WAITING_KINDS = frozenset({
    "money_waiting", "handover_waiting", "correction_requested",
    "warehouse_waiting_verification",
    "bran_confirm_needed", "needs_review", "direct_sale_waiting_md",
    "credit_override_requested", "credit_blocked",
    "damaged_decision_needed", "discrepancy", "merge_suggestion",
    "cleaning_count_difference", "cleaning_return_waiting",
    "returns_waiting", "ageing_reminder", "ageing_escalation",
    "shortage_waiting_md", "correction_decided",
    "procurement_waiting_price",
    # Reject/return dispute stages: sender, then MD, then GM.
    "handover_returned", "money_returned", "return_disputed_md",
    "return_dispute_referred_gm",
})
# resource -> (model, undecided statuses). Anything else = decided.
_UNDECIDED = {
    "money-handovers": ("commerce.MoneyHandover", {"pending", "review"}),
    "corrections": ("api_v1.RecordCorrection", {"pending", "approved"}),
    "record-corrections": ("api_v1.RecordCorrection", {"pending", "approved"}),
    "record_correction": ("api_v1.RecordCorrection", {"pending", "approved"}),
    "production-handovers": ("bag_stock.ProductionTransfer", {"pending", "partial", "disputed", "shortage_waiting_md"}),
    "finished-handovers": ("bag_stock.FinishedHandover", {"pending", "partial", "disputed", "shortage_waiting_md"}),
    "sales-handovers": ("bag_stock.SalesGoodsHandover", {"pending", "partial", "disputed", "shortage_waiting_md"}),
    "direct-sales-issues": ("bag_stock.SalesGoodsHandover", {"pending", "partial", "disputed", "shortage_waiting_md"}),
    "warehouse-deliveries": ("finished_store.WarehouseDelivery", {"pending", "partial", "shortage_waiting_md"}),
    "bran-collections": ("api_v1.BranCollection", {"pending_gm", "pending", "partial", "shortage_waiting_md"}),
    "bran_collection": ("api_v1.BranCollection", {"pending_gm", "pending", "partial", "shortage_waiting_md"}),
    "stock-adjustments": ("api_v1.ApiRecord", {"pending"}),
    "cleaning-jobs": ("bag_stock.CleaningJob", {"in_progress", "pending", "received", "needs_review", "shortage_waiting_md"}),
    "milling-records": ("bag_stock.MillingRecord", {"needs_review"}),
    "packaging-records": ("bag_stock.PackagingRecord", {"needs_review"}),
    # Direct sales are Completed on save: no status is undecided.
    "direct-sales": ("sales.DirectSalePayment", set()),
    "direct_sale": ("sales.DirectSalePayment", set()),
    "warehouse-returns": ("api_v1.WarehouseReturn",
                          {"pending", "partial"}),
    "reverse-acceptance-requests": ("api_v1.ReverseAcceptanceRequest",
                                    {"pending"}),
    "role-changes": ("api_v1.RoleChangeRequest",
                     {"pending_count", "pending_md_review",
                      "recount_requested"}),
    "roles-cover": ("api_v1.RoleAssignment", {"current"}),
    "raw-receipts": ("procurement.RawMaterialReceipt",
                     {"pending", "waiting", ""}),
}

def _record_ref(notification):
    pl = notification.payload or {}
    resource = str(pl.get("resource") or "")
    rid = pl.get("record_id")
    if (not resource or rid is None) and notification.reference:
        parts = str(notification.reference).split(":")
        if len(parts) >= 3 and parts[0] == "api":
            resource = resource or parts[1]
            rid = rid if rid is not None else parts[2]
    return resource, rid

def notification_record_status(notification):
    """Current status of the record a waiting notification points at,
    or None when unknown/not a waiting kind."""
    if notification.kind not in WAITING_KINDS:
        return None
    resource, rid = _record_ref(notification)
    spec = _UNDECIDED.get(resource)
    if not spec or rid is None:
        return None
    from django.apps import apps
    from .request_cache import memo as _memo
    def _fetch():
        try:
            model = apps.get_model(spec[0])
            return model.objects.filter(pk=rid).first()
        except Exception:
            return None
    obj = _memo(("notif_target", resource, str(rid)), _fetch,
                copy_result=False)
    if obj is None:
        return None  # unknown target: never hide blindly
    return str(getattr(obj, "status", "") or
               getattr(obj, "cost_status", "") or
               getattr(obj, "review_status", "") or "")

def notification_needs_action(notification):
    """True only while the underlying record still awaits a decision
    from this notification's recipient. Reading a notification never
    changes this; deciding the record does (Sarah 2026-12-29c 15/20)."""
    if notification.kind not in WAITING_KINDS:
        return False
    resource, rid = _record_ref(notification)
    spec = _UNDECIDED.get(resource)
    status = notification_record_status(notification)
    if status is None:
        return True  # unknown target: keep visible, never hide blindly
    payload = notification.payload or {}
    # A shortage notification waits only while the record itself is
    # shortage_waiting_md; MD close/send-back both decide it, even
    # though a sent-back record is pending again for its owner.
    if notification.kind == "shortage_waiting_md" or \
            payload.get("status") == "shortage_waiting_md":
        return status == "shortage_waiting_md"
    if notification.kind == "correction_decided":
        # Stays as action for the requester while approved (they must
        # edit/resubmit); rejected/applied is an outcome only.
        _cid = payload.get("correction_id")
        if _cid:
            from django.apps import apps as _apps2
            _C = _apps2.get_model("api_v1.RecordCorrection")
            _c = _C.objects.filter(pk=_cid).first()
            if _c is not None:
                return _c.status == "approved"
        return status == "approved"
    if notification.kind == "cleaning_count_difference":
        return status in ("in_progress", "needs_review", "pending",
                          "received")
    # Reject/return dispute: needs action only for the stage actor
    # (sender -> MD -> GM); the receiver's old waiting notification
    # and earlier stage notifications stop needing action at once.
    try:
        from django.apps import apps as _apps3
        _spec3 = _UNDECIDED.get(resource)
        if _spec3 and rid is not None:
            _obj3 = _apps3.get_model(_spec3[0]).objects.filter(
                pk=rid).first()
            _stage3 = str(getattr(_obj3, "dispute_stage", "") or "")
            if _stage3:
                if _stage3 == "rejected_waiting_sender":
                    _sender3 = getattr(_obj3, "sent_by_id", None) or \
                        getattr(_obj3, "sender_id", None)
                    return notification.user_id == _sender3 and \
                        notification.kind in (
                            "handover_returned", "money_returned")
                if _stage3 == "against_waiting_md":
                    return notification.kind == "return_disputed_md"
                if _stage3 == "with_gm_reconcile":
                    return notification.kind == \
                        "return_dispute_referred_gm"
                return False  # settled / return confirmed: decided
    except Exception:
        pass
    if resource == "money-handovers" and status in ("pending", "review"):
        # Part-confirmed money: the receiver has acted on this send;
        # the shortfall stays owing on the sender and needs action
        # again only when additional money is sent (new handover).
        try:
            from django.apps import apps as _apps
            from django.db.models import Sum as _Sum
            _H = _apps.get_model("commerce.MoneyHandover")
            _obj = _H.objects.filter(pk=rid).first()
            if _obj is not None:
                _rec = _obj.receipts.exclude(
                    corrections__status="approved").aggregate(
                    t=_Sum("amount"))["t"] or 0
                if _rec and _rec < _obj.amount:
                    return False
        except Exception:
            pass
    return status in spec[1]


def needs_action_notifications(user_id):
    """Attention notifications whose record still awaits this user."""
    return [n for n in attention_notifications(user_id)[:2000]
            if notification_needs_action(n)]


def needs_action_count(user_id):
    """Undecided count, separate from unread_count: a read item can
    still need action, and an unread outcome needs none."""
    if user_id is None:
        return 0
    from .request_cache import memo as _memo
    return _memo(("needs_action_count", user_id),
                 lambda: len(needs_action_notifications(user_id)))

def resolve_decided_notifications(user_id):
    """Decided items are NOT auto-read: unread stays until the person
    reads it. Needs-action is computed from record status separately.
    Kept as a no-op for callers; returns 0."""
    return 0


def mark_notification_read(notification):
    """Opening a notification marks only it read. No decision is made."""
    if not notification.is_read or notification.read_at is None:
        notification.is_read = True
        if notification.read_at is None:
            notification.read_at = timezone.now()
        notification.save(update_fields=["is_read", "read_at"])
    return notification

def mark_all_notifications_read(user_id):
    """Read All: every row read, no record decided. Undecided items
    still needs_action until the responsible person acts."""
    return Notification.objects.filter(
        user_id=user_id, is_read=False).update(
            is_read=True, read_at=timezone.now())

def attention_notifications(user_id):
    """Queryset of a user's attention notifications, newest first.

    Attention = every kind except the suppressed FYI/team kinds (legacy
    rows of those kinds may still exist in the DB; they are never shown
    or counted). Unknown/legacy kinds (``""``, ``demo``) still count:
    they were shown to the user, so hiding them would strand the badge.
    """
    return (Notification.objects.filter(user_id=user_id)
            .exclude(kind__in=SUPPRESSED_EVENTS).order_by("-id"))


def unread_notifications(user_id):
    """Unread attention rows only. ``read_at`` stamped means read even
    if a legacy row still has ``is_read=False`` (phantom badge)."""
    return attention_notifications(user_id).filter(
        is_read=False, read_at__isnull=True)


def unread_count(user_id):
    """The one unread-badge number, used by list meta, read/read-all,
    auth/me, custody and dashboard alike."""
    if user_id is None:
        return 0
    from .request_cache import memo as _memo, view_as_context
    def _count():
        # MD view-as is read-only: never mark the viewed staff
        # member's decided notifications read on their behalf.
        if view_as_context() is None:
            resolve_decided_notifications(user_id)
        return unread_notifications(user_id).count()
    return _memo(("unread_count", user_id), _count)
#: Call-site extra_roles may only widen to these roles per event; any other
#: extra role is ignored so a create/issue can never broadcast to a team.
ALLOWED_EXTRA_ROLES = {
    "needs_review": {"gm", "md"},
    "shortage_waiting_md": {"md"},
    "bran_event": {"gm", "md"},
    "warehouse_waiting_verification": {"gm"},
    "procurement_waiting_price": {"md"},
    "correction_requested": {"md"},
    "security_alert": {"md"},
    "ageing_reminder": {"gm", "md", "raw_store", "production",
                        "finished_store", "sales_manager"},
    "ageing_escalation": {"gm", "md", "raw_store", "production",
                          "finished_store", "sales_manager"},
    "cleaning_return_waiting": {"raw_store"},
    "discrepancy": {"gm", "md"},
    "credit_override_requested": {"md"},
    "credit_blocked": {"md"},
    "handover_disputed": {"gm"},
    "handover_partial": {"md"},
    "return_confirmed": {"md"},
    "money_disputed": {"md"},
    "cleaning_count_difference": {"gm", "md"},
    "damaged_decision_needed": {"gm", "md"},
    "merge_suggestion": {"md"},
    "stock_warning": {"gm"},
    "return_disputed_md": {"md"},
    "return_dispute_referred_gm": {"gm"},
}
#: Actor is the person who just did it: never self-notify, except system
#: reminders where "actor" carries the responsible person, and test push.
_ACTOR_MAY_RECEIVE = frozenset(
    {"test_push", "ageing_reminder", "ageing_escalation"})
_RESOURCE_SCREENS = {
    "production-handovers": "handover_detail",
    "finished-handovers": "handover_detail",
    "sales-handovers": "handover_detail",
    "direct-sales-issues": "handover_detail",
    "money-handovers": "money_detail",
    "warehouse-deliveries": "warehouse_verification",
    "cleaning-jobs": "cleaning_detail",
    "corrections": "correction_detail",
    "record_correction": "correction_detail",
    "bran_collection": "bran_confirm",
    "bran-collections": "bran_confirm",
    "expenses": "expenses",
    "reports": "report_summary",
    "report-summary": "report_summary",
    "direct-sales": "direct_sale_detail",
    "direct_sale": "direct_sale_detail",
    "record-corrections": "correction_detail",
    "staff": "staff_detail",
    "milling-records": "milling_detail",
    "packaging-records": "packaging_detail",
    "stock-adjustments": "stock_adjustment_detail",
    "reported-sales": "sale_detail",
    "team-sales": "sale_detail",
    "team-members": "distribution_detail",
    "distributions": "distribution_detail",
    "cleaning_job": "cleaning_detail",
    "milling_record": "milling_detail",
    "packaging_record": "packaging_detail",
    "bran_collection": "bran_confirm",
}

_ROLE_FILTERS = {
    "md": {"role": "md"},
    "managing_director": {"role": "md"},
    "gm": {"role": "manager"},
    "manager": {"role": "manager"},
    "general_manager": {"role": "manager"},
    "raw_store": {"role": "store_officer", "store_type": "raw"},
    "raw": {"role": "store_officer", "store_type": "raw"},
    "finished_store": {"role": "store_officer", "store_type": "finished"},
    "finished": {"role": "store_officer", "store_type": "finished"},
    "production": {"role": "production_officer"},
    "production_officer": {"role": "production_officer"},
    "sales_manager": {"role": "sales_manager"},
}


def users_for_role(role_key):
    """Active ``accounts.User`` list for a role token.

    ``md`` -> role md; ``gm``/``manager`` -> role manager; ``raw_store`` /
    ``finished_store`` -> store_officer with that store_type; ``production``
    -> production_officer; ``sales_manager`` -> sales_manager. Only
    ``status='active'`` users. Unknown token raises ``ValueError``.
    Tokens are case-insensitive.
    """
    if isinstance(role_key, str):
        role_key = role_key.strip().lower()
    try:
        filters = _ROLE_FILTERS[role_key]
    except (KeyError, TypeError):
        raise ValueError(f"unknown role token: {role_key!r}") from None
    from accounts.models import User
    users = list(User.objects.filter(status="active", **filters).order_by("id"))
    # Covering staff receive the covered role's notifications; the
    # absent holder does not (their access is paused).
    try:
        from .role_management import RoleAssignment
        _token = {"manager": "gm", "raw_store": "raw_store",
                  "finished_store": "finished_store",
                  "production": "production",
                  "sales_manager": "sales_manager", "gm": "gm",
                  "md": "md"}.get(role_key)
        if _token:
            cover = RoleAssignment.objects.filter(
                role=_token, is_current=True, is_cover=True).first()
            if cover:
                users = [u for u in users if u.pk != cover.covers_user_id]
                cover_user = User.objects.filter(
                    pk=cover.user_id, status="active").first()
                if cover_user and cover_user not in users:
                    users.append(cover_user)
    except Exception:
        pass
    return users


def _uid_of(user):
    """User object or int id -> int id; None -> None."""
    if user is None:
        return None
    uid = getattr(user, "pk", user)
    if isinstance(uid, str) and uid.strip().isdigit():
        uid = int(uid.strip())
    if isinstance(uid, bool) or not isinstance(uid, int):
        raise ValueError("user must be a user object with an integer pk or an int id")
    return uid


def _active_ids(ids):
    """Subset of ids that are existing, active accounts.User rows."""
    ids = [i for i in dict.fromkeys(ids) if i is not None]
    if not ids:
        return set()
    from accounts.models import User
    return set(User.objects.filter(pk__in=ids, status="active")
               .values_list("pk", flat=True))


def _resolve_recipient_ids(entry, actor, sender, receiver,
                           extra_users, extra_roles, only_users):
    """Ordered, deduped recipient ids (active users only)."""
    if only_users is not None:
        # Targeted helpers: matrix supplies metadata, not recipients.
        ids = [_uid_of(u) for u in only_users]
    else:
        named = {"actor": actor, "sender": sender, "receiver": receiver}
        ids = []
        for token in entry["recipients"]:
            if token in named:
                uid = _uid_of(named[token])
                if uid is not None:
                    ids.append(uid)
            else:
                ids.extend(u.pk for u in users_for_role(token))
    ids.extend(_uid_of(u) for u in (extra_users or ()))
    for role in (extra_roles or ()):
        ids.extend(u.pk for u in users_for_role(role))
    ids = [i for i in dict.fromkeys(ids) if i is not None]
    active = _active_ids(ids)
    return [i for i in ids if i in active]


def notify_event(event, *, actor=None, sender=None, receiver=None,
                 reference="", title=None, body=None, deep_link="",
                 screen="", payload=None, extra_users=(), extra_roles=(),
                 dedupe_suffix="", transport=None, _only_users=None):
    """Notify everyone the matrix says must hear about ``event``.

    ``actor``/``sender``/``receiver``/``extra_users`` accept user objects or
    int ids; ``extra_roles`` accepts role tokens (see
    :func:`users_for_role`). Returns the list of ``Notification`` rows
    (newly created plus already-existing deduped ones), in recipient order.
    Users skipped by a disabled non-critical preference, or inactive/missing
    users, get no row and are not returned.

    Push is attempted only for newly created rows, only to that user's
    active devices, with the generic matrix title/body. ``title``/``body``
    override the in-app text only.
    """
    if event in SUPPRESSED_EVENTS:
        return []  # FYI/team event: visible in app + reports, not notified
    try:
        entry = MATRIX[event]
    except (KeyError, TypeError):
        raise ValueError(f"unknown notification event: {event!r}") from None
    if event == "security_alert":
        _action = str((payload or {}).get("action") or "")
        if _action not in ("reset_request", "login_lockout"):
            # Password reset/suspend already notify via staff_changed;
            # a second generic security alert is noise.
            return []
    if payload is not None and not isinstance(payload, dict):
        raise ValueError("payload must be a dict or None")
    reference = "" if reference is None else str(reference)
    event_key = f"{event}:{reference}:{dedupe_suffix or ''}"[:200]
    eff_screen = (screen or entry["screen"])[:120]
    eff_deep_link = str(deep_link or "")[:300]
    # Human text only: raw internal references (api:staff:14) and endpoint
    # paths must never reach a person's screen. Reference stays structured.
    import re as _re
    def _human(text):
        text = _re.sub(r"\s*Reference:\s*\S+\.?\s*$", "", str(text))
        text = _re.sub(r"\bapi:[A-Za-z0-9_:\-]+", "", text)
        text = _re.sub(r"/api/v1/\S*", "", text)
        return _re.sub(r"\s{2,}", " ", text).strip()
    eff_title = _human(title or entry["title"])[:255] or entry["title"]
    eff_body = _human(body) if body is not None else entry["body"]

    # Extra roles only widen where the policy allows; never broadcast.
    allowed = ALLOWED_EXTRA_ROLES.get(event, set())
    extra_roles = tuple(r for r in (extra_roles or ())
                        if str(r).strip().lower() in allowed)
    eff_entry = entry
    if event == "handover_disputed" and "md" in extra_roles \
            and "gm" not in extra_roles:
        # Goods dispute is sender+GM; legacy callers naming MD get GM.
        extra_roles = tuple("gm" if r == "md" else r for r in extra_roles)
    if event == "cleaning_count_difference" and not extra_roles:
        # Tier from the facts when a caller does not name one: final
        # shortfall or over-received is critical (MD), else warning (GM).
        _pl = payload or {}
        def _num(k):
            try:
                return float(_pl.get(k) or 0)
            except (TypeError, ValueError):
                return 0
        if _num("shortfall") > 0 or _num("shortfall_bags") > 0 or \
                _num("over_received") > 0 or _pl.get("over_issued") or \
                str(dedupe_suffix or "").startswith("over_received"):
            extra_roles = ("md",)
    if event in ("needs_review", "cleaning_count_difference") and extra_roles:
        # Warning -> GM only, critical/final -> MD only, never both.
        eff_entry = {**entry, "recipients": list(extra_roles)[:1]}
        extra_roles = ()
    recipient_ids = _resolve_recipient_ids(
        eff_entry, actor, sender, receiver, extra_users, extra_roles,
        _only_users)
    if event.startswith("bran_"):
        # Owner 2026-12-27: production never gets bran notifications.
        from accounts.models import User as _U
        _prod = set(_U.objects.filter(pk__in=recipient_ids,
                                      role="production_officer")
                    .values_list("pk", flat=True))
        recipient_ids = [i for i in recipient_ids if i not in _prod]
    if event not in _ACTOR_MAY_RECEIVE:
        actor_id = _uid_of(actor)
        if actor_id is not None:
            recipient_ids = [i for i in recipient_ids if i != actor_id]
    if event in ("ageing_reminder", "ageing_escalation"):
        # Never remind the sender/creator about their own waiting item.
        sender_id = _uid_of(sender)
        if sender_id is not None:
            recipient_ids = [i for i in recipient_ids if i != sender_id]
    if event in REVIEWER_DECISION_EVENTS:
        # Only the actual reviewer (MD / GM per matrix) hears that a
        # record needs their decision. The sender is excluded however
        # they were added (receiver, extra_users, reviewer role), and
        # on the normal path non-reviewer extra_users are dropped too.
        # Targeted helpers (notify_user/notify_roles) keep their explicit
        # target, but still never the sender.
        sender_id = _uid_of(sender)
        if sender_id is not None:
            recipient_ids = [i for i in recipient_ids if i != sender_id]
        if _only_users is None and recipient_ids:
            # Actual reviewer tier for THIS event only: critical
            # needs-review is MD-only even if GM is passed as an
            # extra_user; warehouse/bran confirmation is GM-only.
            _tokens = [str(r).strip().lower()
                       for r in list(eff_entry["recipients"])
                       + list(extra_roles or ())]
            _roles = tuple({"md": "md", "gm": "manager"}[r]
                           for r in dict.fromkeys(_tokens)
                           if r in ("md", "gm")) or _REVIEWER_ROLES
            from accounts.models import User as _U
            reviewers = set(_U.objects.filter(
                pk__in=recipient_ids, role__in=_roles,
                status="active").values_list("pk", flat=True))
            try:
                from .models import RoleAssignment as _RA
                _cover_roles = [r for r in _tokens if r in ("md", "gm")]
                reviewers |= set(_RA.objects.filter(
                    role__in=_cover_roles, is_current=True,
                    is_cover=True, user_id__in=recipient_ids)
                    .values_list("user_id", flat=True))
            except Exception:
                pass
            recipient_ids = [i for i in recipient_ids if i in reviewers]
    if not recipient_ids:
        return []

    if not entry["critical"]:
        disabled = set(NotificationPreference.objects.filter(
            user_id__in=recipient_ids, category=entry["category"],
            enabled=False).values_list("user_id", flat=True))
        recipient_ids = [i for i in recipient_ids if i not in disabled]
        if not recipient_ids:
            return []

    # Deep link to the real record: resource + record_id + action ride in
    # payload, screen/deep_link on the row and in push data.
    payload = dict(payload or {})
    _aliases = {"milling_record": "milling-records",
                "packaging_record": "packaging-records",
                "cleaning_job": "cleaning-jobs",
                "bran_collection": "bran-collections",
                "record_correction": "record-corrections"}
    if payload.get("resource") in _aliases:
        payload["resource"] = _aliases[payload["resource"]]
    if not payload.get("resource") and reference.count(":") >= 2:
        _parts = reference.split(":")
        payload["resource"] = _aliases.get(_parts[1], _parts[1])
        if _parts[-1].isdigit():
            payload.setdefault("record_id", int(_parts[-1]))
    if payload.get("record_id") is None and reference.rsplit(":", 1)[-1].isdigit():
        payload["record_id"] = int(reference.rsplit(":", 1)[-1])
    if not payload.get("resource"):
        payload["resource"] = eff_screen or event
    if payload.get("record_id") is None:
        _tail = reference.rsplit(":", 1)[-1] if reference else ""
        payload["record_id"] = int(_tail) if _tail.isdigit() else 0
    payload.setdefault("action", dedupe_suffix or event)
    if event == "needs_review":
        _labels = {"milling-records": "Milling needs review",
                   "packaging-records": "Packaging needs review",
                   "stock-adjustments": "Stock adjustment needs decision",
                   "bran-collections": "Bran collection needs review",
                   "cleaning-jobs": "Cleaning needs review"}
        _label = _labels.get(payload.get("resource"))
        if _label and not title:
            eff_title = _label
            eff_body = "Open the record to review it."
    if not screen and payload.get("resource") in _RESOURCE_SCREENS \
            and not event.startswith("correction_"):
        # Correction notifications open the correction (edit/decide),
        # payload carries exact record_id + correction_id.
        eff_screen = _RESOURCE_SCREENS[payload["resource"]]
    if not eff_deep_link and payload.get("resource") and payload.get("record_id"):
        eff_deep_link = f"noor://{payload['resource']}/{payload['record_id']}"

    rows, created_rows = [], []
    for uid in recipient_ids:
        defaults = {
            "title": eff_title, "body": eff_body, "kind": event[:60],
            "reference": reference[:80], "category": entry["category"],
            "deep_link": eff_deep_link, "screen": eff_screen,
            "payload": payload,
        }
        try:
            with transaction.atomic():
                row, created = Notification.objects.get_or_create(
                    user_id=uid, event_key=event_key, defaults=defaults)
        except IntegrityError:  # concurrent replay won the race
            row = Notification.objects.get(user_id=uid, event_key=event_key)
            created = False
        rows.append(row)
        if created:
            created_rows.append(row)

    if created_rows:
        _push_created(event, entry, created_rows, reference,
                      eff_screen, eff_deep_link, transport)
    return rows


def _push_created(event, entry, created_rows, reference, screen,
                  deep_link, transport):
    """Best-effort push for newly created rows; sets push_status on each."""
    try:
        resolved = resolve_push_transport(transport)
    except PushNotConfigured:
        for row in created_rows:
            _set_push_status(row, "not_configured")
        return
    for row in created_rows:
        tokens = list(Device.objects.filter(user_id=row.user_id,
                                            is_active=True)
                      .exclude(push_token="")
                      .exclude(push_token__isnull=True)
                      .values_list("push_token", flat=True))
        tokens = list(dict.fromkeys(t for t in tokens if t and t.strip()))
        if not tokens:
            _set_push_status(row, "no_device")
            continue
        data = {"event": str(event), "kind": str(event),
                "reference": str(reference),
                "screen": str(screen), "deep_link": str(deep_link),
                "notification_id": str(row.pk),
                "resource": str((row.payload or {}).get("resource", "")),
                "record_id": str((row.payload or {}).get("record_id", "")),
                "action": str((row.payload or {}).get("action", "")),
                "title": entry["title"], "body": entry["body"]}
        sent = 0
        not_configured = False
        for token in tokens:
            try:
                # Generic matrix text only: never payload amounts/names,
                # never the caller's in-app title/body.
                resolved.send(token, entry["title"], entry["body"], data)
                sent += 1
            except PushNotConfigured:
                not_configured = True
                break
            except Exception as exc:
                if getattr(exc, "dead_token", False):
                    Device.objects.filter(
                        user_id=row.user_id, push_token=token).update(
                            push_token="", is_active=False)
                continue
        if not_configured:
            _set_push_status(row, "not_configured")
        else:
            _set_push_status(row, "sent" if sent else "failed")


def _set_push_status(row, status):
    if row.push_status != status:
        row.push_status = status
        row.save(update_fields=["push_status"])


def notify_user(user_or_id, event, **kw):
    """Notify exactly one user about ``event`` (matrix metadata, critical /
    preference / dedupe / push rules still apply; matrix recipients do not).
    ``extra_users``/``extra_roles`` in ``kw`` add further targeted users."""
    return notify_event(event, _only_users=[user_or_id], **kw)


def notify_roles(roles, event, **kw):
    """Notify exactly the active users in ``roles`` about ``event`` (matrix
    metadata and rules apply; matrix recipients do not)."""
    users = []
    for role in roles:
        users.extend(users_for_role(role))
    return notify_event(event, _only_users=users, **kw)


def resend_unread_push(user, *, transport=None, device=None, limit=200,
                       days=30, include_sent=False):
    """Offline catch-up push: re-send recent unread attention rows.

    Called on device register / login (reconnect). Sends at most
    ``limit`` most-recent unread attention notifications from the last
    ``days`` days, oldest first so the newest lands on top, to the
    given ``device`` only or else all the user's active devices.
    Rows already ``push_status="sent"`` are skipped unless
    ``include_sent`` (new/rotated/reactivated device: that device may
    never have seen them). Text is always the generic matrix title/body
    (fallback generic text for legacy kinds) -- never the row's own
    title/body, which may carry amounts/names. ``data`` carries the
    deep link + ``notification_id`` so the app opens the exact record
    and dedupes a push it already received. Never raises for push
    problems; returns a counts dict for the API response/log.
    """
    uid = _uid_of(user)
    result = {"attempted": 0, "sent": 0, "failed": 0,
              "not_configured": 0, "no_device": 0,
              "notification_ids": [], "unread_count": 0}
    if uid is None:
        return result
    result["unread_count"] = unread_count(uid)
    if not result["unread_count"]:
        return result
    qs = unread_notifications(uid).filter(
        created_at__gte=timezone.now() - timedelta(days=days))
    if not include_sent:
        qs = qs.exclude(push_status="sent")
    rows = list(qs[:max(1, int(limit))])
    rows.reverse()  # oldest first
    if not rows:
        return result
    if device is not None:
        tokens = [device.push_token] if (
            device.is_active and device.push_token
            and device.push_token.strip()) else []
    else:
        tokens = list(Device.objects.filter(user_id=uid, is_active=True)
                      .exclude(push_token="")
                      .exclude(push_token__isnull=True)
                      .values_list("push_token", flat=True))
        tokens = list(dict.fromkeys(t for t in tokens if t and t.strip()))
    result["attempted"] = len(rows)
    result["notification_ids"] = [r.pk for r in rows]
    if not tokens:
        for row in rows:
            _set_push_status(row, "no_device")
        result["no_device"] = len(rows)
        return result
    try:
        resolved = resolve_push_transport(transport)
    except PushNotConfigured:
        for row in rows:
            _set_push_status(row, "not_configured")
        result["not_configured"] = len(rows)
        return result
    for row in rows:
        entry = MATRIX.get(row.kind) or {}
        title = entry.get("title") or "You have a notification"
        body = entry.get("body") or "Open Noor Foods to see it."
        payload = row.payload or {}
        data = {"event": str(row.kind), "kind": str(row.kind),
                "reference": str(row.reference or ""),
                "screen": str(row.screen or entry.get("screen", "")),
                "deep_link": str(row.deep_link or ""),
                "notification_id": str(row.pk),
                "resource": str(payload.get("resource", "")),
                "record_id": str(payload.get("record_id", "")),
                "action": str(payload.get("action", "")),
                "title": title, "body": body,
                "catch_up": "1",
                "unread_count": str(result["unread_count"])}
        sent = 0
        not_configured = False
        for token in list(tokens):
            try:
                resolved.send(token, title, body, data)
                sent += 1
            except PushNotConfigured:
                not_configured = True
                break
            except Exception as exc:
                if getattr(exc, "dead_token", False):
                    Device.objects.filter(
                        user_id=uid, push_token=token).update(
                            push_token="", is_active=False)
                    tokens.remove(token)
                continue
        if not_configured:
            _set_push_status(row, "not_configured")
            result["not_configured"] += 1
        elif sent:
            _set_push_status(row, "sent")
            result["sent"] += 1
        else:
            _set_push_status(row, "failed")
            result["failed"] += 1
    result["unread_count"] = unread_count(uid)
    return result


# --------------------------------------------------------------------------
# Device registration / rotation (shared phones: own-login only)
# --------------------------------------------------------------------------

def register_device(user, device_id, push_token="", platform="",
                    transport=None, catch_up=True):
    """Register/refresh ``user``'s device and return the ``Device`` row.

    Token rotation: a non-empty ``push_token`` is removed from every other
    device row holding it (another user on a shared phone, or a stale row
    for this user) and those rows are deactivated, so a push token only
    ever reaches the user who most recently logged in with it. An empty
    ``push_token``/``platform`` leaves the stored value untouched.

    Catch-up: registering (app start / reconnect / re-login) re-sends
    push for recent unread attention rows to this device -- all of them
    when the device is new, was inactive, or the token changed, else
    only rows not already ``sent`` (no repeat spam on every app start).
    Best-effort: a push failure never fails registration. The counts
    dict is attached as ``device.catch_up`` for the API response.
    """
    uid = _uid_of(user)
    if uid is None:
        raise ValueError("user is required")
    device_id = str(device_id or "").strip()
    if not device_id:
        raise ValueError("device_id is required")
    push_token = str(push_token or "").strip()
    platform = str(platform or "").strip()
    with transaction.atomic():
        if push_token:
            Device.objects.filter(push_token=push_token).exclude(
                user_id=uid, device_id=device_id).update(
                    push_token="", is_active=False)
        device, _created = Device.objects.get_or_create(
            user_id=uid, device_id=device_id)
        _was_inactive = not device.is_active
        _old_token = device.push_token
        updates = []
        if push_token and device.push_token != push_token:
            device.push_token = push_token
            updates.append("push_token")
        if platform and device.platform != platform:
            device.platform = platform
            updates.append("platform")
        if not device.is_active:
            device.is_active = True
            updates.append("is_active")
        if updates:
            device.save(update_fields=updates + ["last_seen_at"])
    device.catch_up = None
    if catch_up and device.is_active and device.push_token:
        try:
            device.catch_up = resend_unread_push(
                uid, transport=transport, device=device,
                include_sent=bool(_created or _was_inactive
                                  or device.push_token != _old_token))
        except Exception:
            _log.exception("catch-up push on register failed")
    return device


def unregister_device(user, device_id=None, push_token=None):
    """Deactivate ``user``'s device(s) and clear their push tokens.

    Matches by ``device_id`` and/or ``push_token``; with neither, all of the
    user's devices are unregistered. Returns how many rows were updated.
    """
    uid = _uid_of(user)
    if uid is None:
        raise ValueError("user is required")
    qs = Device.objects.filter(user_id=uid)
    if device_id is not None:
        qs = qs.filter(device_id=str(device_id))
    if push_token is not None:
        qs = qs.filter(push_token=str(push_token))
    return qs.update(push_token="", is_active=False)


def deactivate_user_devices(user_id):
    """Logout: deactivate all of the user's devices (tokens kept, so a
    later ``register_device`` on re-login reactivates them; push already
    skips inactive devices). Returns how many rows were updated."""
    uid = _uid_of(user_id)
    if uid is None:
        raise ValueError("user_id is required")
    return Device.objects.filter(user_id=uid, is_active=True).update(
        is_active=False)


# --------------------------------------------------------------------------
# Manual remind (pass 3): POST /api/v1/notifications/remind/
# --------------------------------------------------------------------------
#: Resource spellings the app sends (list path trimmed) -> canonical.
_REMIND_ALIASES = {"bran/collections": "bran-collections",
                   "bran_collection": "bran-collections",
                   "record_correction": "record-corrections"}
#: Who must act when the record names no single recipient (mirrors the
#: ageing sources / reviewer tiers). Money route is resolved per record.
_REMIND_FALLBACK_ROLE = {
    "expenses": "md", "corrections": "md", "record-corrections": "md",
    "stock-adjustments": "md", "warehouse-deliveries": "gm",
    "bran-collections": "gm", "milling-records": "gm",
    "packaging-records": "gm", "cleaning-jobs": "raw_store",
    "production-handovers": "production",
    "finished-handovers": "finished_store",
    "sales-handovers": "sales_manager",
    "direct-sales-issues": "sales_manager",
}
_REMIND_RECEIVER_ATTRS = ("recipient_id", "receiver_id", "assigned_to_id",
                          "assignee_id")
_REMIND_SENDER_ATTRS = ("sent_by_id", "sender_id", "issued_by_id",
                        "recorded_by_id", "created_by_id",
                        "requested_by_id", "officer_id", "owner_id")


def _remind_first_id(obj, attrs):
    for attr in attrs:
        value = getattr(obj, attr, None)
        if value not in (None, ""):
            return value
    payload = getattr(obj, "payload", None)
    if isinstance(payload, dict):
        for attr in attrs:
            if payload.get(attr) not in (None, ""):
                return payload[attr]
    return None


def remind_responsible(user, role, data):
    """Re-notify the ONE person responsible for a waiting record.

    App contract: ``{record_id, reference?, resource, reason?}`` from the
    >48h Remind button. Fail-closed: unknown resource/record, a decided
    record, a record not yet 48h old, an unrelated caller, reminding
    yourself, or no unambiguous responsible person all refuse and notify
    nobody. Returns ``(http_status, payload)``; error payloads carry
    ``code``/``message``/``fields`` for the dispatcher's error shape.
    One manual reminder per record per day (dedupe bucket), so repeat
    taps return the existing row instead of spamming the person.
    """
    def fail(status, code, message, fields=None):
        return status, {"code": code, "message": message,
                        "fields": fields or {}}

    data = data if isinstance(data, dict) else {}
    resource = str(data.get("resource") or "").strip().strip("/")
    resource = _REMIND_ALIASES.get(resource, resource)
    spec = _UNDECIDED.get(resource)
    if spec is None or not spec[1]:
        return fail(422, "validation_failed",
                    "This record cannot be reminded.",
                    {"resource": ["Unknown or already-decided resource."]})
    record_id = data.get("record_id", data.get("id"))
    if isinstance(record_id, bool) or record_id in (None, ""):
        return fail(422, "validation_failed", "Choose a record.",
                    {"record_id": ["Record id is required."]})
    try:
        record_id = int(record_id)
    except (TypeError, ValueError):
        return fail(422, "validation_failed", "Choose a record.",
                    {"record_id": ["Record id must be a number."]})
    from django.apps import apps
    model = apps.get_model(spec[0])
    obj = model.objects.filter(pk=record_id).first()
    if obj is None:
        return fail(404, "not_found", "Record not found.")
    if resource == "stock-adjustments" and \
            getattr(obj, "kind", None) != "stock-adjustments":
        return fail(404, "not_found", "Record not found.")
    status = str(getattr(obj, "status", "") or
                 getattr(obj, "review_status", "") or "")
    if status not in spec[1]:
        return fail(409, "already_decided",
                    "This record has already been decided.")
    created = getattr(obj, "created_at", None) or getattr(obj, "date", None)
    if created is None:
        return fail(422, "validation_failed",
                    "This record has no waiting-since date.")
    from datetime import datetime, time as _time
    if not isinstance(created, datetime):
        created = datetime.combine(created, _time.min)
    if timezone.is_naive(created):
        created = timezone.make_aware(
            created, timezone.get_current_timezone())
    if timezone.now() - created <= timedelta(hours=48):
        return fail(409, "not_aged",
                    "Reminders are for records waiting over 48 hours.")
    sender_id = _remind_first_id(obj, _REMIND_SENDER_ATTRS)
    if role not in ("gm", "md") and \
            (sender_id is None or int(sender_id) != user.pk):
        return fail(403, "forbidden_role",
                    "Only the sender or GM/MD can remind about this record.")
    receiver_id = _remind_first_id(obj, _REMIND_RECEIVER_ATTRS)
    if receiver_id is not None and sender_id is not None and \
            int(receiver_id) == int(sender_id):
        receiver_id = None  # never remind the sender about their own item
    responsible_id = None
    if receiver_id is not None:
        active = _active_ids([int(receiver_id)])
        if active:
            responsible_id = int(receiver_id)
    if responsible_id is None:
        fallback = _REMIND_FALLBACK_ROLE.get(resource)
        if resource == "money-handovers":
            fallback = "md" if getattr(obj, "route", "") == "gm_to_md" \
                else "gm"
        if resource in ("milling-records", "packaging-records"):
            note = str(getattr(obj, "review_note", "") or "").lower()
            if note.startswith(("[critical]", "critical")):
                fallback = "md"
        if not fallback:
            return fail(409, "no_responsible_person",
                        "No responsible person is named on this record.")
        # Permanent roles are single-holder: assignment wins; an
        # ambiguous legacy duplicate fails closed rather than
        # notifying a whole role.
        from .role_management import current_holder
        holder, _conflicts = current_holder(fallback)
        if holder is None or getattr(holder, "status", "active") != "active":
            return fail(409, "no_responsible_person",
                        "No single responsible person holds that role.")
        responsible_id = holder.pk
    if responsible_id == user.pk:
        return fail(403, "forbidden_role",
                    "You cannot remind yourself.")
    if sender_id is not None and responsible_id == int(sender_id):
        return fail(409, "no_responsible_person",
                    "The sender is the only person on this record.")
    reference = f"api:{resource}:{record_id}"[:80]
    rows = notify_user(
        responsible_id, "ageing_reminder", actor=user,
        sender=sender_id if sender_id is not None else user,
        receiver=responsible_id, reference=reference,
        dedupe_suffix=f"manual-{timezone.localdate().isoformat()}",
        payload={"resource": resource, "record_id": record_id,
                 "action": "manual_remind"})
    if not rows:
        return fail(409, "no_responsible_person",
                    "The responsible person could not be notified.")
    return 200, {"status": "reminder_sent", "resource": resource,
                 "record_id": record_id,
                 "responsible_user_id": responsible_id,
                 "notification_id": rows[0].pk}
