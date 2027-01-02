"""v2 gap endpoints G1-G14 (API_CONTRACT.md section 15).

Handled before the generic dispatcher paths in views.handle(). Every
handler is role-checked by the registry gate in views.dispatch plus the
owner/recorder checks noted per endpoint. No profit/margin anywhere.
"""
import csv
import io
import json
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db.models import Sum
from django.http import FileResponse, HttpResponse, JsonResponse
from django.utils import timezone

from . import aggregates as AG
from . import auth as A
from .models import (ApiRecord, Attachment, CommissionStatementRecord, Device,
                     ExportJob, Notification, RefreshTokenRecord)
from .serializers import serialize


def err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message, "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}
    body.update(extra)
    return JsonResponse(body, status=status)


def _dec(v, default="0"):
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


def _model(label):
    try:
        return apps.get_model(label)
    except (LookupError, ValueError):
        return None


def _notify(event, **kw):
    try:
        from django.db import transaction
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        return None


def _signing(data, user, request):
    """Signing removed: deliberate no-op. Legacy fields are ignored
    and never required; the role check is the only gate."""
    return None


# ---------------------------------------------------------------- G1/G2
def staff_directory(request, user, role):
    User = A.user_model()
    qs = User.objects.filter(status="active").order_by("full_name", "id")
    role_filter = request.GET.get("role")
    rows = []
    for u in qs[:500]:
        api_role = A.role_of(u)
        if role_filter and api_role != role_filter:
            continue
        _phone = getattr(u, "phone", "") or ""
        rows.append({"id": u.pk, "name": u.full_name, "full_name": u.full_name,
                     "role": api_role, "store_type": getattr(u, "store_type", None),
                     "store": getattr(u, "store_type", None),
                     # Call MD (2026-12-30f): the MD row carries the
                     # number he set in Control as md_phone.
                     "phone": _phone or None,
                     "md_phone": _phone or None if api_role == "md"
                     else None})
    return rows


# ---------------------------------------------------------------- G8
def _commission_out(rec, role):
    out = serialize(rec, role)
    out["reference"] = f"COM-{rec.pk}"
    return out


RETAINED_MSG = ("Commission is retained by the seller at the moment of "
                "sale. There is no commission statement to approve or pay; "
                "the seller sends the expected company money to the GM.")


def commission_statements(request, ep, user, role, data, pid):
    """History reads only (owner 2026-12-25). Creating, approving,
    rejecting or paying a commission statement is retired: commission
    was already retained by the seller at each sale."""
    method = ep["method"]
    if method != "GET":
        # Fenced 410 Gone (final cleanup): retained commission means
        # there is nothing to create/approve/reject/pay. History
        # reads (GET) below stay available.
        return err(410, "commission_retained_at_sale", RETAINED_MSG)
    if pid is None:
        qs = CommissionStatementRecord.objects.all()
        if role == "sales_manager":
            qs = qs.filter(sales_manager_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_commission_out(r, role) for r in qs[:200]])
    rec = CommissionStatementRecord.objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if rec is None:
        return err(404, "not_found", "Commission statement not found.")
    if role == "sales_manager" and rec.sales_manager_id != user.pk:
        return err(403, "forbidden_role", "You can only see your own statement.")
    return ok(_commission_out(rec, role))

def resolve_target_packs(sm_id, period_start, supplied=None):
    """App sends no target_packs: use the MD-set SalesTarget for that SM
    and month. Returns int or None when no target exists."""
    try:
        if supplied and int(supplied) > 0:
            return int(supplied)
    except (TypeError, ValueError):
        pass
    Target = _model("pricing.SalesTarget")
    if Target is None:
        return None
    try:
        d = date.fromisoformat(str(period_start)[:10])
    except ValueError:
        return None
    total = Target.objects.filter(sales_manager_id=sm_id, year=d.year,
                                  month=d.month).aggregate(t=Sum("target_qty"))["t"]
    return int(total) if total else None


def commission_app_action(user, role, data, action):
    """App alias paths /commissions/approve|pay/ are retired (owner
    2026-12-25): commission is retained at sale, nothing to
    approve/pay. Fenced 410 Gone with the standard error shape."""
    return err(410, "commission_retained_at_sale", RETAINED_MSG)


# ---------------------------------------------------------------- G9
def devices(request, ep, user, role, data, pid):
    if ep["method"] == "GET":
        qs = Device.objects.filter(user_id=user.pk).order_by("-last_seen_at")
        if role in ("md", "gm") and request.GET.get("user_id"):
            qs = Device.objects.filter(user_id=request.GET["user_id"]).order_by("-last_seen_at")
        return ok([serialize(d, role) for d in qs[:100]])
    dev = Device.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if dev is None:
        return err(404, "not_found", "Device not found.")
    if dev.user_id != user.pk and role != "md":
        return err(403, "forbidden_role", "You can only sign out your own devices.")
    dev.is_active = False; dev.push_token = ""; dev.public_key = ""
    dev.save(update_fields=["is_active", "push_token", "public_key", "last_seen_at"])
    # Revoke refresh tokens bound to that device so the session really ends.
    RefreshTokenRecord.objects.filter(user_id=dev.user_id, device_id=dev.device_id,
                                      revoked_at__isnull=True).update(revoked_at=timezone.now())
    return ok({**serialize(dev, role), "status": "signed_out"})


# ---------------------------------------------------------------- G10
def warehouse_reject(request, user, role, data, pid):
    model = _model("finished_store.WarehouseDelivery")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Delivery not found.")
    bad = _signing(data, user, request)
    if bad:
        return bad
    if obj.status == "rejected":
        return ok({**serialize(obj, role), "idempotent": True})
    if obj.status != "pending" and not _keep_mine(data):
        return err(409, "invalid_transition", f"Delivery is already {obj.status}.",
                   {"current_status": [obj.status]})
    if not str(data.get("reason") or data.get("note") or "").strip():
        return err(422, "reason_required",
                   "Write the reason for rejecting.",
                   {"reason": ["Reason is required."]})
    obj.status = "rejected"; obj.confirmed_at = timezone.now()
    obj.confirm_note = str(data.get("reason") or data.get("note") or "")[:2000]
    obj.confirmed_by_name = getattr(user, "full_name", "") or ""
    obj.save(update_fields=["status", "confirmed_at", "confirm_note", "confirmed_by_name"])
    sender = A.user_model().objects.filter(pk=obj.recorded_by_id).first()
    _notify("warehouse_not_verified", actor=user, sender=sender, receiver=user,
            extra_users=(sender,) if sender else (),
            reference=f"api:warehouse-deliveries:{obj.pk}", dedupe_suffix="rejected",
            payload={"resource": "warehouse-deliveries", "action": "reject"})
    return ok(serialize(obj, role))


def _keep_mine(data):
    return bool(data.get("keep_mine") or data.get("force_resolution") or
                str(data.get("resolution") or "").lower() in
                ("keep_mine", "keep-mine", "mine"))


def direct_sale_decision(user, role, data, pid, approve):
    """Legacy confirm/reject route. Owner 2026-12-27: GM direct sales
    need no review or approval and are Completed on save, so there is
    nothing to decide; answer with the completed record, unchanged."""
    model = _model("sales.DirectSalePayment")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Direct sale not found.")
    if obj.status != "completed":
        obj.status = "completed"
        obj.save(update_fields=["status"])
    return ok({**serialize(obj, role), "idempotent": True,
               "decision_required": False})


def expense_decision(user, role, data, pid, approve):
    """Legacy approve/reject route. The MD records expenses himself
    and each is complete on record, so there is nothing to decide:
    answer with the completed record, unchanged (any legacy
    pending/rejected row is completed, never decided)."""
    if role != "md":
        return err(403, "forbidden_role",
                   "Expenses are for the Managing Director only.")
    model = _model("pricing.OperationalExpense")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Expense not found.")
    if obj.status != "approved":
        obj.status = "approved"
        obj.save(update_fields=["status"])
    return ok({**serialize(obj, role), "idempotent": True,
               "decision_required": False})


def sales_dispute_resolve(request, user, role, data, pid):
    """Resolve a disputed sales handover by direction, never by label
    alone: accepted/received moves custody to the receiver exactly
    once; returned leaves custody with the sender (who then confirms
    the return). Anything else stays disputed."""
    model = _model("bag_stock.SalesGoodsHandover")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Sales handover not found.")
    if getattr(obj, "dispute_stage", ""):
        # Sarah 2026-12-30: closes only through GM Settle.
        from .handover_ops import settle_dispute
        from . import enforcement as _E2
        try:
            obj = settle_dispute("sales-handovers", obj.pk, data,
                                 user, role)
        except _E2.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        return ok(serialize(obj, role, user=user))
    if obj.status != "disputed":
        return err(409, "invalid_transition",
                   "Only a disputed sales handover can be resolved.",
                   {"current_status": [obj.status]})
    if not obj.recipient_id:
        return err(422, "validation_failed",
                   "Choose the receiver before resolving this handover.",
                   {"recipient": ["Choose the receiver."]})
    outcome = str(data.get("outcome") or data.get("decision") or "").lower()
    if outcome in ("received", "accept", "accepted", "confirm"):
        obj.status = "received"
    elif outcome in ("returned", "return", "reject", "rejected"):
        if not str(data.get("reason") or data.get("note") or "").strip():
            return err(422, "reason_required",
                       "Write the reason for returning.",
                       {"reason": ["Reason is required."]})
        obj.status = "returned"
    else:
        return err(422, "validation_failed",
                   "Choose whether the receiver accepted the goods or "
                   "they are being returned. The handover stays disputed "
                   "until then.",
                   {"outcome": ["Choose accepted or returned."]})
    if obj.status == "received":
        from .handover_ops import accept_goods
        from . import enforcement as _E
        try:
            obj = accept_goods("sales-handovers", obj.pk,
                               {"entry_type": "full"},
                               obj.recipient, role)
        except _E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
    else:
        obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
        if data.get("note") or data.get("reason"):
            obj.reason = str(data.get("note") or data.get("reason"))[:300]
        obj.save(update_fields=["status", "decided_by", "decided_at",
                                "reason"])
    parties = [A.user_model().objects.filter(pk=x).first()
               for x in (obj.sent_by_id, obj.recipient_id)]
    parties = tuple(p for p in parties if p)
    _notify("handover_accepted" if obj.status == "received"
            else "handover_returned",
            actor=user, sender=parties[0] if parties else None,
            receiver=parties[-1] if parties else None, extra_users=parties,
            reference=f"api:sales-handovers:{obj.pk}",
            dedupe_suffix=f"resolved:{obj.status}",
            payload={"resource": "sales-handovers", "record_id": obj.pk,
                     "action": "resolve", "outcome": obj.status})
    return ok(serialize(obj, role, user=user))

def money_confirm(user, role, data, pid):
    model = _model("commerce.MoneyHandover")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Money handover not found.")
    if obj.recipient_id != user.pk:
        # Owner 2026-12-26: only the named receiver accepts money.
        return err(403, "wrong_receiver", "Only the named receiver can confirm this money.")
    if getattr(obj, "dispute_stage", "") in (
            "rejected_waiting_sender", "against_waiting_md",
            "with_gm_reconcile"):
        return err(409, "dispute_open",
                   "This money was rejected and is waiting: "
                   "Confirm return, Against the return, then GM "
                   "Settle. It cannot be confirmed until it closes.",
                   {"current_status": [obj.status],
                    "dispute_stage": [obj.dispute_stage]})
    received = money_received_total(obj.pk)
    if obj.status == "confirmed":
        return ok({**serialize(obj, role, user=user), "received_total": format(received.quantize(Decimal("0.01")), "f")})
    if obj.status in ("returned", "returned_confirmed"):
        return err(409, "invalid_transition", "This money was returned.",
                   {"current_status": [obj.status]})
    if obj.status == "partial":
        # Part-confirmed send is decided: the remainder already
        # returned to the sender's Available to send again.
        return err(409, "invalid_transition",
                   "This money was part-confirmed. The remainder is "
                   "back in the sender's available balance.",
                   {"current_status": [obj.status]})
    # Stage 4: confirm is the receiver accepting -- it records the
    # receipt itself (amount given, else the full remaining amount),
    # so the app need not call receipts/ first. An explicit
    # Partial confirm (entry_type="partial") decides the send:
    # confirmed part is gone, remainder returns to the sender's
    # Available (Sarah 2027-01-01, bran send). A part receipt with
    # no entry type stays pending for the rest.
    _remaining = _dec(obj.amount) - received
    _amt_raw = data.get("amount", data.get("received_amount",
                        data.get("amount_received")))
    try:
        _amt = _dec(_amt_raw) if _amt_raw not in (None, "") else _remaining
    except Exception:
        _amt = None
    if _amt is None or _amt <= 0 or _amt > _remaining:
        return err(422, "validation_failed", "Check the fields.",
                   {"amount": ["Enter an amount up to the amount sent."]})
    from .handover_ops import shortage_confirmed as _sc, validate_entry
    from . import enforcement as _E
    if _sc(data):
        return err(422, "validation_failed",
                   "Shortage closure is for goods, not money.",
                   {"shortage_confirmed": [
                       "Money cannot be closed with shortage."]})
    from .handover_ops import entry_type_of as _entry_of
    _entry = _entry_of(data)
    try:
        validate_entry(_remaining, _amt, data, goods=False, field="amount")
    except _E.ApiError as e:
        return err(e.status, e.code, e.message, e.fields)
    Receipt = _model("commerce.MoneyHandoverReceipt")
    Receipt.objects.create(handover_id=obj.pk, amount=_amt,
                           actor_id=user.pk,
                           note=str(data.get("note") or "")[:500])
    received = money_received_total(obj.pk)
    if received < _dec(obj.amount):
        _remainder = _dec(obj.amount) - received
        if _entry == "partial":
            obj.status = "partial"
            obj.decided_by_id = user.pk
            obj.decided_at = timezone.now()
            obj.reason = str(data.get("note") or "")[:500]
            flag = obj.evaluate_confirmation(received)
            obj.save(update_fields=["status", "reason", "decided_by",
                                    "decided_at", "variance_amount",
                                    "confirmation_flag"])
            return ok({**serialize(obj, role, user=user),
                       "received_total": format(received.quantize(Decimal("0.01")), "f"),
                       "remaining_amount": format(_remainder.quantize(Decimal("0.01")), "f"),
                       "returned_to_available": format(_remainder.quantize(Decimal("0.01")), "f"),
                       "confirmation_flag": obj.confirmation_flag})
        return ok({**serialize(obj, role, user=user),
                   "received_total": format(received.quantize(Decimal("0.01")), "f"),
                   "remaining_amount": format(_remainder.quantize(Decimal("0.01")), "f"),
                   "confirmation_flag": obj.confirmation_flag})
    obj.status = "confirmed"; obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
    flag = obj.evaluate_confirmation(received)
    obj.save(update_fields=["status", "reason", "decided_by", "decided_at",
                            "variance_amount", "confirmation_flag"])
    if flag == "shortfall":
        sender = A.user_model().objects.filter(pk=obj.sender_id).first()
        _notify("money_disputed", actor=user, sender=sender, receiver=user,
                extra_roles=("md",),
                reference=f"api:money-handovers:{obj.pk}",
                dedupe_suffix="confirmed_shortfall",
                payload={"resource": "money-handovers",
                         "confirmation_flag": "shortfall",
                         "expected_amount": str(obj.expected_amount),
                         "received_total": str(received)})
    return ok({**serialize(obj, role, user=user),
               "received_total": format(received.quantize(Decimal("0.01")), "f"),
               "expected_amount": format(obj.expected_amount, "f")
               if obj.expected_amount is not None else None,
               "variance_amount": format(obj.variance_amount, "f")
               if obj.variance_amount is not None else None,
               "confirmation_flag": obj.confirmation_flag})


def money_received_total(handover_id):
    Receipt = _model("commerce.MoneyHandoverReceipt")
    if Receipt is None:
        return Decimal("0")
    v = Receipt.objects.filter(handover_id=handover_id).exclude(
        corrections__status="approved").aggregate(t=Sum("amount"))["t"]
    return _dec(v or 0)


# ---------------------------------------------------------------- G12
def staff_edit(user, role, data, pid):
    User = A.user_model()
    u = User.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if u is None:
        return err(404, "not_found", "Staff member not found.")
    if data.get("store_type") not in (None, "", "raw", "finished"):
        return err(422, "validation_failed", "Unknown store type.", {"store_type": ["Choose raw store or finished store."]})
    if data.get("sales_user_type") not in (None, "", "promoter", "driver"):
        return err(422, "validation_failed", "Unknown sales user type.",
                   {"sales_user_type": ["Choose promoter or driver."]})
    # Exact role names and codes (Sarah 2027-01-01). MD assigns a
    # vacant role to unassigned staff directly, no count-to-GM;
    # a holder moving/losing a role stays counted swap/removal.
    from .role_management import (holder_role as _hr,
                                  normalize_role as _nr,
                                  current_holder as _holder,
                                  sync_existing_assignments as _sync,
                                  _start_assignment, _set_user_role)
    _raw_role = data.get("role", data.get("assigned_role",
                                          data.get("role_title")))
    _squashed = str(_raw_role or "").strip().lower().replace(
        "-", "_").replace(" ", "_")
    _no_role = _squashed in ("", "unassigned", "none", "no_role",
                             "select", "null")
    _new_role = None if _no_role else _nr(
        _raw_role, data.get("store_type"))
    if _raw_role is not None and not _no_role and not _new_role:
        return err(422, "validation_failed", "Unknown role.",
                   {"role": ["Unknown role."]})
    if getattr(u, "is_last_active_md", False) and _new_role != "md" \
            and _raw_role is not None:
        return err(409, "last_md", "This is the last active MD account. Create another MD first.")
    _current = _hr(u)
    _direct_assign = False
    if _raw_role is not None and _new_role != _current:
        if _no_role or _current:
            return err(409, "role_change_required",
                       "Use a counted role change to change this "
                       "staff member's role.")
        if _new_role == "md":
            return err(422, "md_not_assignable",
                       "MD cannot be assigned here.",
                       {"role": ["MD is never in this list."]})
        _sync(user)
        _existing, _conflicts = _holder(_new_role)
        if _conflicts:
            return err(409, "role_conflict",
                       "This role has more than one holder. "
                       "Resolve it in role management first.")
        if _existing is not None:
            return err(409, "role_occupied",
                       "This role already has a holder. Only "
                       "vacant roles can be assigned directly.",
                       {"role": ["Role occupied."]})
        _direct_assign = True
    if "store_type" in data and not _direct_assign and \
            (data.get("store_type") or None) != (u.store_type or None):
        return err(409, "role_change_required",
                   "Use a counted role change to change the store role.")
    if data.get("username") and data["username"] != u.username and \
            User.objects.filter(username=data["username"]).exists():
        return err(409, "username_taken", "Username already exists.")
    for f in ("username", "full_name", "sales_user_type", "notes"):
        if f in data:
            setattr(u, f, data[f] or None
                    if f == "sales_user_type" else data[f])
    u.save()
    if _direct_assign:
        _start_assignment(_new_role, u, user,
                          "Assigned directly by MD")
        _set_user_role(u, _new_role)
        if u.status != "active":
            u.status = "active"
            u.save(update_fields=["status"])
    _notify("staff_changed", actor=user, sender=user, receiver=u, extra_users=(u,),
            extra_roles=("md",), reference=f"api:staff:{u.pk}",
            dedupe_suffix=f"edited:{timezone.now().isoformat()}",
            payload={"action": "edited", "username": u.username})
    return ok({**A.public_user(u), "store_type": u.store_type,
               "sales_user_type": u.sales_user_type, "notes": u.notes,
               "assigned_role": _new_role if _direct_assign
               else _current})


def staff_delete(user, role, data, pid):
    User = A.user_model()
    u = User.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if u is None:
        return err(404, "not_found", "Staff member not found.")
    if u.pk == user.pk:
        return err(409, "invalid_transition", "You cannot delete your own account.")
    if getattr(u, "is_last_active_md", False):
        return err(409, "last_md", "This is the last active MD account. Create another MD first.")
    from .role_management import holder_role as _hr2
    if _hr2(u):
        return err(409, "role_change_required",
                   "This staff member holds a permanent role. Remove "
                   "them through a counted role change; their records "
                   "remain.")
    blockers = {}
    for model in apps.get_models():
        if model is User:
            continue
        for f in model._meta.concrete_fields:
            if f.is_relation and f.related_model is User:
                n = model.objects.filter(**{f"{f.name}_id": u.pk}).count()
                if n:
                    blockers[f"{model._meta.label}.{f.name}"] = n
    # created_by self-reference counts as a record too
    created = User.objects.filter(created_by_id=u.pk).count()
    if created:
        blockers["accounts.User.created_by"] = created
    generic = ApiRecord.objects.filter(owner_id=u.pk).count()
    if generic:
        blockers["api_v1.ApiRecord.owner"] = generic
    if blockers:
        return err(409, "invalid_transition",
                   "This staff member has records and cannot be deleted. Dismiss them instead.",
                   {"records": [json.dumps(blockers)], "suggested_action": ["dismiss"]})
    # Only auth artefacts remain: remove them with the account.
    Device.objects.filter(user_id=u.pk).delete()
    Notification.objects.filter(user_id=u.pk).delete()
    RefreshTokenRecord.objects.filter(user_id=u.pk).delete()
    from .models import IdempotencyRecord, NotificationPreference
    IdempotencyRecord.objects.filter(user_id=u.pk).delete()
    NotificationPreference.objects.filter(user_id=u.pk).delete()
    username = u.username
    u.delete()
    return ok({"status": "deleted", "id": int(pid), "username": username})


# ---------------------------------------------------------------- G13
def attachment_download(user, role, pid, download=True):
    """Evidence photo serving (2026-12-29d 2). Auth is enforced by
    dispatch (401 unauthenticated); here only the uploader, a party
    to the record referencing the attachment, or MD/GM oversight
    may view it -- never other staff. The app loads the download
    path with its Bearer token; there is no public URL."""
    try:
        att = Attachment.objects.filter(pk=pid).first()
    except Exception:
        att = None
    if att is None:
        return err(404, "not_found", "Attachment not found.")
    from .corrections_20261229d import attachment_allowed
    if not attachment_allowed(att, user, role):
        return err(403, "forbidden_role",
                   "Only the uploader, the other party to this "
                   "record, the MD or GM can view this evidence photo.")
    if not download:
        # Metadata mode carries a data URL the app can decode with
        # its auth header already applied (no public signed URL).
        _data_url = None
        if att.file:
            try:
                import base64 as _b64
                with att.file.open("rb") as _fh:
                    _raw = _fh.read()
                if len(_raw) <= 8 * 1024 * 1024:
                    _data_url = ("data:%s;base64,%s" % (
                        att.content_type or "image/jpeg",
                        _b64.b64encode(_raw).decode()))
            except Exception:
                _data_url = None
        return ok({"id": str(att.id), "filename": att.filename,
                   "content_type": att.content_type, "size_bytes": att.size_bytes,
                   "owner_id": att.owner_id, "private": True, "locked": True,
                   "url": _data_url, "download_url": _data_url,
                   "file": _data_url,
                   "download_path": f"/api/v1/attachments/{att.id}/download/",
                   "evidence_path": f"/api/v1/attachments/{att.id}/evidence/",
                   "metadata_path": f"/api/v1/attachments/{att.id}/",
                   "created_at": att.created_at.isoformat()
                   if att.created_at else None})
    if not att.file:
        return err(404, "not_found", "Attachment file is missing.")
    try:
        fh = att.file.open("rb")
    except Exception:
        return err(404, "not_found", "Attachment file is missing.")
    resp = FileResponse(fh, content_type=att.content_type or "application/octet-stream")
    resp["Content-Disposition"] = f'attachment; filename="{att.filename or att.id}"'
    resp["Cache-Control"] = "private, no-store"
    return resp


_RECEIPT_MODELS = [
    "commerce.ReportedSale", "commerce.MoneyHandover", "sales.DirectSalePayment",
    "bag_stock.ProductionTransfer", "bag_stock.FinishedHandover",
    "bag_stock.SalesGoodsHandover", "bag_stock.CleaningJob",
    "procurement.RawMaterialReceipt", "finished_store.WarehouseDelivery",
    "bag_stock.MillingRecord", "bag_stock.PackagingRecord",
    "production.BranReceipt", "production.BrandSale",
    "commerce.MoneyCorrectionRequest", "sales.SalesDistributionRecord",
    "sales.SalesResult", "pricing.OperationalExpense",
    "api_v1.BranCollection", "api_v1.RecordCorrection",
]


# Owning role(s) that may see a full receipt besides the parties and
# MD/GM oversight. Production is never an owning role for bran.
_RECEIPT_OWNING_ROLES = {
    "ReportedSale": ("sales_manager",),
    "MoneyHandover": ("sales_manager", "gm"),
    "DirectSalePayment": ("gm",),
    "ProductionTransfer": ("raw_store", "production"),
    "FinishedHandover": ("production", "finished_store"),
    "SalesGoodsHandover": ("finished_store", "sales_manager", "gm"),
    "CleaningJob": ("raw_store",),
    "RawMaterialReceipt": ("raw_store",),
    "WarehouseDelivery": ("finished_store", "gm"),
    "MillingRecord": ("production",),
    "PackagingRecord": ("production",),
    "BranReceipt": ("raw_store",),
    "BrandSale": ("raw_store", "gm"),
    "BranCollection": ("raw_store", "gm"),
    "MoneyCorrectionRequest": ("sales_manager", "gm"),
    "SalesDistributionRecord": ("sales_manager",),
    "SalesResult": ("sales_manager",),
    "OperationalExpense": ("md",),  # GM sees no expenses at all
    "RecordCorrection": (),
}
_RECEIPT_KIND_ROLES = {
    "bran-collections": ("raw_store", "gm"),
    "team-sales": ("sales_manager",),
    "stock-adjustments": ("finished_store",),
    "customers": ("raw_store", "sales_manager", "gm"),
    "cleaners": ("raw_store",), "suppliers": ("raw_store",),
    "products": (), "pack-sizes": (),
}
_BRAN_CLASSES = ("BranReceipt", "BrandSale", "BranCollection")


def _receipt_full_allowed(obj, user, role):
    """Full fields only for a party, the owning role, or MD/GM
    oversight. Everyone else (and the public) gets the public-safe
    reference/status/quantity/date/verified only."""
    if user is None or role is None:
        return False
    cls = obj.__class__.__name__
    if role == "production" and (cls in _BRAN_CLASSES or
                                 getattr(obj, "kind", "") == "bran-collections"):
        return False
    if cls == "OperationalExpense":
        return role == "md"
    if role in ("md", "gm"):
        return True
    parties = {getattr(obj, a, None) for a in
               ("recorded_by_id", "sent_by_id", "sender_id", "recipient_id",
                "receiver_id", "officer_id", "issued_by_id",
                "received_by_id", "requested_by_id", "owner_id",
                "created_by_id", "confirmed_by_id")}
    if user.pk in parties:
        return True
    if cls == "ApiRecord":
        return role in _RECEIPT_KIND_ROLES.get(obj.kind, ())
    return role in _RECEIPT_OWNING_ROLES.get(cls, ())


def _receipt_out(obj, reference, status, quantity, date, verified,
                 full=True, user=None, role=None):
    from .qr import payload_for_obj
    from .serializers import plain_label, serialize
    from .serializers import RECORD_TYPES
    _rtype = (obj.kind if obj.__class__.__name__ == "ApiRecord"
              else RECORD_TYPES.get(obj.__class__.__name__,
                                    obj.__class__.__name__))
    from .serializers import (genuine_shortage, quantity_label,
                              unit_for_class)
    _unit = unit_for_class(obj.__class__.__name__)
    if status in ("shortage_waiting_md", "closed_with_shortage") \
            and not genuine_shortage(obj):
        # No shortage ticked: never label a receipt as shortage.
        status = ("pending" if status == "shortage_waiting_md"
                  else "accepted")
    out = {"reference": reference, "status": status,
           "status_label": plain_label(status), "quantity": quantity,
           "unit": _unit,
           "unit_label": "₦" if _unit == "naira" else _unit,
           "quantity_label": quantity_label(quantity, _unit),
           "date": date.isoformat() if hasattr(date, "isoformat") else date,
           "verified": verified}
    if not full or not _receipt_full_allowed(obj, user, role):
        # Public / non-party lookup: never leak record fields or a
        # genuine signed qr_payload for a guessed/typed reference.
        return out
    out["record_type"] = _rtype; out["resource"] = _rtype
    out["qr_payload"] = payload_for_obj(obj)
    out["record_id"] = getattr(obj, "pk", None)
    # Money/expense receipts: quantity is the amount, never null-zero.
    if out.get("quantity") is None:
        _amt = getattr(obj, "amount", None)
        if _amt is not None:
            out["quantity"] = str(_amt)
            out["amount"] = str(_amt)
    try:
        out["fields"] = serialize(obj, role, user=user)
    except Exception:
        out["fields"] = {}
    return out


def receipt_lookup(code, full=True, user=None, role=None):
    """Signed QR payload first, then generic records, then synthesized
    <XXX>-<id> bound references (typed by hand). Returns "invalid" for a
    Noor-looking QR payload whose signature fails. Full fields are
    party/owning-role scoped; otherwise public-safe only."""
    from .qr import parse_payload
    subject = parse_payload(code)
    if subject == "invalid":
        return "invalid"
    if subject:
        if subject.startswith("g:"):
            rec = ApiRecord.objects.filter(reference=subject[2:]).first()
            if rec is None:
                return None
            p = rec.payload or {}
            return _receipt_out(rec, rec.reference, rec.status,
                                p.get("quantity") or p.get("qty"),
                                p.get("date") or rec.created_at.date(), True,
                                full=full, user=user, role=role)
        if subject.startswith("m:"):
            label, _, pk = subject[2:].rpartition(":")
            model = _model(label)
            obj = model.objects.filter(pk=pk).first() if model else None
            if obj is None:
                return None
            return _bound_receipt(obj, verified=True, full=full,
                                  user=user, role=role)
        return "invalid"
    rec = ApiRecord.objects.filter(reference=code).first()
    if rec:
        p = rec.payload or {}
        return _receipt_out(rec, rec.reference, rec.status,
                            p.get("quantity") or p.get("qty"),
                            p.get("date") or rec.created_at.date(), False,
                            full=full, user=user, role=role)
    m = re.fullmatch(r"([A-Z]{3})-(\d+)", str(code or "").strip().upper())
    if not m:
        return None
    prefix, pk = m.group(1), int(m.group(2))
    for label in _RECEIPT_MODELS:
        model = _model(label)
        if model is None or model.__name__[:3].upper() != prefix:
            continue
        obj = model.objects.filter(pk=pk).first()
        if obj is None:
            continue
        return _bound_receipt(obj, verified=False, full=full,
                              user=user, role=role)
    return None


def _bound_receipt(obj, verified, full=True, user=None, role=None):
    qty = None
    for f in ("packs", "bags", "quantity", "num_bags", "qty_sold", "qty_given",
              "issued_bags", "qty_sacks"):
        if getattr(obj, f, None) is not None:
            qty = getattr(obj, f)
            break
    d = getattr(obj, "date", None) or (obj.created_at.date()
                                       if getattr(obj, "created_at", None) else None)
    reference = (getattr(obj, "reference", None)
                 or getattr(obj, "reference_no", None)
                 or f"{obj.__class__.__name__[:3].upper()}-{obj.pk}")
    status = getattr(obj, "status", None) or getattr(
        obj, "review_status", "recorded")
    return _receipt_out(obj, reference, status, qty, d, verified,
                        full=full, user=user, role=role)

def build_export_csv(report, params):
    """Real report CSVs (G13). Returns (csv_text, row_count)."""
    params = params or {}
    date_from = params.get("from") or params.get("date_from")
    date_to = params.get("to") or params.get("date_to")
    report = str(report or "weekly").lower()
    out = io.StringIO(); writer = csv.writer(out)

    def ranged(qs, field="date"):
        if date_from:
            qs = qs.filter(**{f"{field}__gte": date_from})
        if date_to:
            qs = qs.filter(**{f"{field}__lte": date_to})
        return qs

    if report in ("weekly", "sales"):
        if report == "weekly" and not date_from:
            today = timezone.localdate()
            date_from = (today - timedelta(days=today.weekday())).isoformat()
        writer.writerow(["source", "id", "date", "buyer", "material", "packs",
                         "unit_price", "total", "status"])
        n = 0
        Reported = _model("commerce.ReportedSale")
        for s in ranged(Reported.objects.all()).order_by("date", "id")[:5000]:
            writer.writerow(["reported_sale", s.pk, s.date, s.buyer, s.material,
                             s.packs, s.unit_price, s.total, "recorded"]); n += 1
        Direct = _model("sales.DirectSalePayment")
        for s in ranged(Direct.objects.all()).order_by("date", "id")[:5000]:
            writer.writerow(["direct_sale", s.pk, s.date, s.buyer_name, s.material_type,
                             s.qty_sold, s.unit_price, s.total_sale_value, s.status]); n += 1
        return out.getvalue(), n
    if report == "production":
        writer.writerow(["source", "id", "date", "material", "shift", "bags",
                         "powder_kg", "packs", "review_status"])
        n = 0
        for s in ranged(_model("bag_stock.MillingRecord").objects.all()).order_by("date", "id")[:5000]:
            writer.writerow(["milling", s.pk, s.date, s.material, s.shift, s.bags,
                             s.powder_kg, "", s.review_status]); n += 1
        for s in ranged(_model("bag_stock.PackagingRecord").objects.all()).order_by("date", "id")[:5000]:
            writer.writerow(["packaging", s.pk, s.date, s.material, s.shift, "",
                             s.powder_used_kg or "", s.packs, s.review_status]); n += 1
        return out.getvalue(), n
    if report == "deliveries":
        writer.writerow(["id", "date", "warehouse_name",
                         "state", "delivery_name", "supply_to",
                         "driver_name", "material", "packs", "status"])
        n = 0
        for s in ranged(_model("finished_store.WarehouseDelivery").objects.all()).order_by("date", "id")[:5000]:
            writer.writerow([s.pk, s.date,
                             s.display_warehouse_name, s.state,
                             s.delivery_name, s.supply_to, s.driver_name,
                             s.material_type, s.quantity, s.status]); n += 1
        return out.getvalue(), n
    if report == "money":
        writer.writerow(["id", "date", "route", "method", "amount", "status",
                         "sender_id", "recipient_id"])
        n = 0
        for s in ranged(_model("commerce.MoneyHandover").objects.all()).order_by("date", "id")[:5000]:
            writer.writerow([s.pk, s.date, s.route, s.method, s.amount, s.status,
                             s.sender_id, s.recipient_id]); n += 1
        return out.getvalue(), n
    if report == "expenses":
        writer.writerow(["id", "date", "description", "amount", "status"])
        n = 0
        for s in ranged(_model("pricing.OperationalExpense").objects.all()).order_by("date", "id")[:5000]:
            writer.writerow([s.pk, s.date, s.description, s.amount, s.status]); n += 1
        return out.getvalue(), n
    return None, 0


def _pdf_escape(text):
    return (str(text).replace("\\", "\\\\").replace("(", "\\(")
            .replace(")", "\\)"))


def pdf_from_csv_text(csv_text, title):
    """Minimal valid PDF 1.4 from export CSV text, stdlib only.

    requirements.txt has no PDF library (no reportlab/fpdf), so this
    writes uncompressed Helvetica text pages directly. Cell values are
    the exact CSV strings (Decimal amounts stay Decimal-formatted, no
    float round-trip); long cells are truncated to their column width
    and the CSV remains the full-fidelity export. Non-Latin-1 glyphs
    (e.g. the naira sign) render as '?' in this base-14 font.
    """
    rows = list(csv.reader(io.StringIO(csv_text or "")))
    header = rows[0] if rows else []
    body = rows[1:] if len(rows) > 1 else []
    # Landscape A4-ish page, monospace-ish layout via fixed char widths.
    page_w, page_h, margin, font = 842, 595, 36, 7
    char_w = font * 0.6
    usable = int((page_w - 2 * margin) / char_w)
    ncols = max(len(header), 1)
    widths = []
    for i in range(ncols):
        longest = max([len(str(r[i])) if i < len(r) else 0
                       for r in rows] or [0])
        widths.append(max(6, min(longest, 28)))
    # Scale down proportionally if the table is wider than the page.
    total = sum(widths) + 3 * (ncols - 1)
    if total > usable:
        widths = [max(4, int(w * usable / total)) for w in widths]

    def line(row):
        cells = []
        for i, w in enumerate(widths):
            value = str(row[i]) if i < len(row) else ""
            if len(value) > w:
                value = value[:max(w - 1, 0)] + "~" if w > 1 else "~"
            cells.append(value.ljust(w))
        return " | ".join(cells)

    lines = [str(title), ""]
    if header:
        lines += [line(header), "-" * min(usable, len(line(header)))]
    lines += [line(r) for r in body] or ["(no rows)"]
    lines += ["", f"{len(body)} rows"]
    per_page = 52
    pages = [lines[i:i + per_page]
             for i in range(0, len(lines), per_page)] or [[str(title)]]

    objects = []  # bytes per object, 1-based

    def add(obj):
        objects.append(obj if isinstance(obj, bytes)
                       else obj.encode("latin-1", "replace"))
        return len(objects)

    font_id = add("<< /Type /Font /Subtype /Type1 "
                  "/BaseFont /Helvetica >>")
    page_ids = []
    content_ids = []
    for page_lines in pages:
        stream = ["BT /F1 %d Tf %d %d Td 10 TL" % (font, margin,
                                                    page_h - margin)]
        for text in page_lines:
            stream.append("(%s) Tj T*" % _pdf_escape(text))
        stream.append("ET")
        data = "\n".join(stream).encode("latin-1", "replace")
        content_ids.append(add(b"<< /Length %d >>\nstream\n" % len(data)
                               + data + b"\nendstream"))
        page_ids.append(None)  # filled once Pages id is known
    pages_id = len(objects) + len(page_ids) + 1
    for i, content_id in enumerate(content_ids):
        page_ids[i] = add(
            "<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] "
            "/Contents %d 0 R /Resources << /Font << /F1 %d 0 R >> >> >>"
            % (pages_id, page_w, page_h, content_id, font_id))
    assert add("<< /Type /Pages /Kids [%s] /Count %d >>"
               % (" ".join("%d 0 R" % p for p in page_ids),
                  len(page_ids))) == pages_id
    catalog_id = add("<< /Type /Catalog /Pages %d 0 R >>" % pages_id)

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objects) + 1, catalog_id, xref))
    return bytes(out)


def build_export_pdf(report, params):
    """(pdf_bytes, row_count) for a report, or (None, 0) if unknown.

    Reuses build_export_csv so PDF and CSV always carry identical rows.
    """
    csv_text, row_count = build_export_csv(report, params)
    if csv_text is None:
        return None, 0
    title = "Noor Foods - %s report" % str(report or "weekly").title()
    return pdf_from_csv_text(csv_text, title), row_count


# ---------------------------------------------------------------- G6/G7
def review_record(user, role, data, pid, label):
    model = _model(label)
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Record not found.")
    if "Packaging" in label:
        # Packaging tier removed: always normal, nothing to review.
        if obj.review_status != "normal":
            obj.review_status = "normal"
            obj.save(update_fields=["review_status"])
        return ok(serialize(obj, role, user=user))
    decision = str(data.get("decision") or data.get("review_status") or "").lower()
    mapping = {"approve": "approved", "approved": "approved", "reject": "rejected",
               "rejected": "rejected", "needs_review": "needs_review",
               "review": "needs_review"}
    if decision not in mapping:
        return err(422, "validation_failed", "Choose what to do with this record.",
                   {"decision": ["Choose approve, reject or needs review."]})
    if obj.review_status in ("approved", "rejected"):
        return err(409, "invalid_transition", "This record was already reviewed.",
                   {"current_status": [obj.review_status]})
    # Tier gate: warning is the GM's, critical is the MD's, never both.
    from .serializers import _plain_note, _tier_of
    tier = _tier_of(obj.review_note, obj.review_status)
    if tier == "warning" and role != "gm":
        return err(403, "forbidden_role",
                   "This warning is for the GM to review.")
    if tier == "critical" and role != "md":
        return err(403, "forbidden_role",
                   "This critical record is for the MD to review.")
    if tier == "needs_review" and role not in ("gm", "md"):
        return err(403, "forbidden_role", "Only the GM or MD reviews this.")
    new_status = mapping[decision]
    note = str(data.get("note") or "")[:300]
    obj.review_status = new_status; obj.reviewed_by_id = user.pk
    obj.reviewed_at = timezone.now()
    if new_status == "needs_review" and tier in ("warning", "critical"):
        # Preserve the flag tier while it stays in review.
        obj.review_note = (f"{tier.title()}: "
                           f"{note or _plain_note(obj.review_note)}")[:300]
    else:
        obj.review_note = note
    obj.save(update_fields=["review_status", "reviewed_by", "reviewed_at", "review_note"])
    officer = A.user_model().objects.filter(pk=obj.officer_id).first()
    resource = ("milling-records" if "Milling" in label
                else "packaging-records")
    _notify("production_review_decided", actor=user, sender=officer,
            receiver=officer,
            extra_users=(officer,) if officer else (),
            reference=f"api:{resource}:{obj.pk}",
            dedupe_suffix=f"review:{obj.review_status}",
            payload={"resource": resource, "record_id": obj.pk,
                     "decision": obj.review_status, "flag_level": tier})
    return ok(serialize(obj, role, user=user))

def review_status(role, pid, label):
    model = _model(label)
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Record not found.")
    if "Packaging" in label:
        return ok({"id": obj.pk, "review_status": "normal",
                   "flag_level": "normal", "flagged_for_gm": False,
                   "flagged_for_md": False,
                   "reviewed_by": obj.reviewed_by_id,
                   "reviewed_at": obj.reviewed_at.isoformat() if obj.reviewed_at else None,
                   "review_note": "", "record": serialize(obj, role)})
    return ok({"id": obj.pk, "review_status": obj.review_status,
               "reviewed_by": obj.reviewed_by_id,
               "reviewed_at": obj.reviewed_at.isoformat() if obj.reviewed_at else None,
               "review_note": obj.review_note, "record": serialize(obj, role)})


def stock_adjustments(request, ep, user, role, pid):
    qs = ApiRecord.objects.filter(kind="stock-adjustments")
    if pid is not None:
        rec = qs.filter(pk=pid).first() if str(pid).isdigit() else None
        if rec is None:
            return err(404, "not_found", "Stock adjustment not found.")
        if role == "finished_store" and rec.owner_id != user.pk:
            return err(403, "forbidden_role", "You can only see your own adjustments.")
        return ok(serialize(rec, role))
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    return ok([serialize(r, role) for r in qs[:200]])


# ---------------------------------------------------------------- G14 generic/bound updates
def generic_update(user, role, data, pid, kind):
    rec = ApiRecord.objects.filter(kind=kind, pk=pid).first() if str(pid).isdigit() else None
    if rec is None:
        return err(404, "not_found", "Record not found.")
    payload = dict(rec.payload or {})
    for k, v in data.items():
        if k not in ("id", "kind", "reference", "status"):
            payload[k] = v
    rec.payload = payload
    rec.save(update_fields=["payload", "updated_at"])
    return ok(serialize(rec, role))


def bound_update(user, role, data, pid, label, allowed):
    model = _model(label)
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Record not found.")
    for f in allowed:
        if f in data:
            setattr(obj, f, data[f])
    try:
        obj.full_clean(exclude=[f.name for f in model._meta.concrete_fields if f.auto_created])
    except Exception as e:
        return err(422, "validation_failed", "Check the fields.",
                   dict(getattr(e, "message_dict", {}) or {"detail": [str(e)[:200]]}))
    obj.save()
    return ok(serialize(obj, role))


# ---------------------------------------------------------------- dispatcher
def handle_v2(request, ep, user, role, params, data):
    """Return a response for v2 routes, or None to fall through."""
    path, method = ep["path"], ep["method"]
    pid = params.get("id")
    if path == "/api/v1/staff/directory/":
        return ("paginate", staff_directory(request, user, role))
    if path == "/api/v1/notifications/preferences/":
        return ("preferences", None)
    if path.startswith("/api/v1/commissions/statements"):
        return commission_statements(request, ep, user, role, data, pid)
    if path in ("/api/v1/commissions/approve/", "/api/v1/commissions/pay/"):
        return commission_app_action(user, role, data, path.rstrip("/").split("/")[-1])
    if path == "/api/v1/expenses/{id}/decision/":
        decision = str(data.get("decision") or "").lower()
        if decision in ("approve", "approved"):
            return expense_decision(user, role, data, pid, True)
        if decision in ("reject", "rejected"):
            return expense_decision(user, role, data, pid, False)
        return err(422, "validation_failed", "Choose approve or reject.",
                   {"decision": ["Choose approve or reject."]})
    if path == "/api/v1/devices/" or path in ("/api/v1/devices/{id}/revoke/",
                                              "/api/v1/devices/{id}/"):
        return devices(request, ep, user, role, data, pid)
    if path == "/api/v1/warehouse-deliveries/{id}/reject/":
        return warehouse_reject(request, user, role, data, pid)
    if path == "/api/v1/direct-sales/{id}/confirm/":
        return direct_sale_decision(user, role, data, pid, True)
    if path == "/api/v1/direct-sales/{id}/reject/":
        return direct_sale_decision(user, role, data, pid, False)
    if path == "/api/v1/expenses/{id}/approve/":
        return expense_decision(user, role, data, pid, True)
    if path == "/api/v1/expenses/{id}/reject/":
        return expense_decision(user, role, data, pid, False)
    if path == "/api/v1/sales-handovers/{id}/resolve/":
        return sales_dispute_resolve(request, user, role, data, pid)
    if path == "/api/v1/money-handovers/{id}/confirm/":
        return money_confirm(user, role, data, pid)
    if path in ("/api/v1/direct-sales/price/", "/api/v1/prices/current/",
                "/api/v1/sales-handovers/price/") and method == "GET":
        # MD-set company/direct price, locked for the GM form. Same
        # robust lookup as the direct-sale save (views._direct_sale_
        # price): alias/case/size variants and a future start date
        # still return the price the form displays.
        from datetime import date as _date
        from pricing.models import (normalize_price_channel,
                                    normalize_price_material,
                                    normalize_price_size)
        # Channel-aware (2026-12-29c 7): Finished Store Send to
        # Sales Manager loads the MD sales_manager price; direct
        # sale loads company. Default stays company for old clients.
        _channel_raw = (request.GET.get("channel")
                        or request.GET.get("price_channel")
                        or request.GET.get("recipient_role")
                        or ("sales_manager"
                            if path == "/api/v1/sales-handovers/price/"
                            else "company"))
        channel = normalize_price_channel(_channel_raw) or "company"
        material = normalize_price_material(
            request.GET.get("material")
            or request.GET.get("material_type") or "")
        size = normalize_price_size(
            request.GET.get("product_size")
            or request.GET.get("pack_size")
            or request.GET.get("pack_size_kg") or "10kg")
        try:
            on = _date.fromisoformat(
                str(request.GET.get("date") or "")[:10])
        except ValueError:
            on = _date.today()
        PriceConfig = _model("pricing.PriceConfig")
        prices = {}
        mats = [material] if material in ("wheat", "maize") else ["wheat", "maize"]
        for mat in mats:
            price = PriceConfig.get_active_price(
                channel, mat, size, on)
            prices[mat] = (format(price.quantize(Decimal("0.01")), "f")
                           if price is not None else None)
        _both = {}
        for _ch in ("sales_manager", "company"):
            _both[_ch] = {}
            for mat in ("wheat", "maize"):
                _p = PriceConfig.get_active_price(
                    _ch, mat, size, on)
                _both[_ch][mat] = (
                    format(_p.quantize(Decimal("0.01")), "f")
                    if _p is not None else None)
        _unit = prices.get(material) if material in mats else None
        return ok({"channel": channel,
                   "channel_label": ("Sales Manager"
                                     if channel == "sales_manager"
                                     else "Company direct"),
                   "product_size": size, "pack_size": size,
                   "pack_size_kg": size.replace("kg", ""),
                   "material": material if material in mats else None,
                   "material_label": (material.title()
                                      if material in mats else None),
                   "date": on.isoformat(),
                   "prices": prices,
                   "prices_by_channel": _both,
                   "price_locked": True,
                   "price_set": _unit is not None,
                   "price": _unit,
                   "price_per_pack": _unit,
                   "md_price": _unit,
                   "locked_price": _unit,
                   "unit_price": _unit})
    if path == "/api/v1/staff/{id}/" and method in ("PATCH", "PUT", "POST"):
        return staff_edit(user, role, data, pid)
    if path == "/api/v1/staff/{id}/delete/" or \
            (path == "/api/v1/staff/{id}/" and method == "DELETE"):
        return staff_delete(user, role, data, pid)
    if path in ("/api/v1/attachments/{id}/download/",
                "/api/v1/attachments/{id}/evidence/",
                "/api/v1/evidence/{id}/"):
        return attachment_download(user, role, pid, download=True)
    if path == "/api/v1/attachments/{id}/":
        return attachment_download(user, role, pid, download=False)
    if path == "/api/v1/exports/" and method == "GET":
        return ok([serialize(j, role) for j in ExportJob.objects.order_by("-id")[:100]])
    if path == "/api/v1/exports/{id}/download/":
        job = ExportJob.objects.filter(pk=pid).first() if str(pid).isdigit() else None
        if job is None:
            return err(404, "not_found", "Export not found.")
        if (job.fmt or "csv").lower() == "pdf":
            # PDF is regenerated from the stored CSV snapshot, so the
            # download always matches the rows exported at creation.
            pdf = pdf_from_csv_text(
                job.csv_text or "",
                "Noor Foods - %s report" % str(job.report).title())
            resp = HttpResponse(pdf, content_type="application/pdf")
            resp["Content-Disposition"] = \
                f'attachment; filename="noor-{job.report}-{job.pk}.pdf"'
            return resp
        resp = HttpResponse(job.csv_text or "", content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="noor-{job.report}-{job.pk}.csv"'
        return resp
    if path == "/api/v1/milling-records/{id}/review/":
        return review_record(user, role, data, pid, "bag_stock.MillingRecord")
    if path == "/api/v1/packaging-records/{id}/review/":
        return review_record(user, role, data, pid, "bag_stock.PackagingRecord")
    if path == "/api/v1/milling-records/{id}/review-status/":
        return review_status(role, pid, "bag_stock.MillingRecord")
    if path == "/api/v1/packaging-records/{id}/review-status/":
        return review_status(role, pid, "bag_stock.PackagingRecord")
    if path in ("/api/v1/stock-adjustments/", "/api/v1/stock-adjustments/{id}/") and method == "GET":
        return stock_adjustments(request, ep, user, role, pid)
    if path == "/api/v1/cleaning-jobs/{id}/close/":
        return ("cleaning_close", pid)
    if method == "PATCH" and ep["resource"] in ("customers", "cleaners", "suppliers",
                                                 "products", "pack-sizes"):
        return generic_update(user, role, data, pid, ep["resource"])
    if path == "/api/v1/customers/{id}/" and method == "GET":
        rec = ApiRecord.objects.filter(kind="customers", pk=pid).first() if str(pid).isdigit() else None
        if rec is None:
            return err(404, "not_found", "Customer not found.")
        out = serialize(rec, role)
        bal = [c for c in AG.customer_balances(role, user)["customers"] if c["customer_id"] == rec.pk]
        if bal and "outstanding_balance" in bal[0]:
            out["outstanding_balance"] = bal[0]["outstanding_balance"]
        return ok(out)
    if path == "/api/v1/team-members/{id}/" and method == "PATCH":
        return bound_update(user, role, data, pid, "sales.SalesPerson",
                            ("name", "channel", "phone", "status", "notes"))
    if path == "/api/v1/warehouses/{id}/" and method == "PATCH":
        return err(422, "warehouse_typed_name",
                   "Type the warehouse name on each delivery. "
                   "There is no warehouse list to edit.")
    return None
