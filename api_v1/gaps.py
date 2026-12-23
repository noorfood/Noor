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
from . import signing as S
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
    """Same three proofs as views.require_signing; returns error response or None."""
    try:
        if data.get("challenge_id") and data.get("signature"):
            S.verify_signature(user.pk, data.get("device_id") or request.headers.get("X-Device-Id", ""),
                               data["challenge_id"], data["signature"],
                               data.get("signature_method", "fingerprint"))
        elif data.get("pin"):
            S.verify_pin(user.pk, data["pin"])
        elif data.get("password"):
            S.verify_password_reentry(user, data["password"])
        else:
            return err(422, "signing_required",
                       "Sign this action with fingerprint challenge, PIN, or password.",
                       {"signature": ["Signing is required for this action."]})
    except S.SigningError as e:
        return err(e.status, e.code, e.message, e.fields)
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
        rows.append({"id": u.pk, "name": u.full_name, "full_name": u.full_name,
                     "role": api_role, "store_type": getattr(u, "store_type", None),
                     "store": getattr(u, "store_type", None)})
    return rows


# ---------------------------------------------------------------- G8
def _commission_out(rec, role):
    out = serialize(rec, role)
    out["reference"] = f"COM-{rec.pk}"
    return out


def commission_statements(request, ep, user, role, data, pid):
    method = ep["method"]
    if method == "POST" and pid is None:
        from .commission_api import build_statement, statement_from_records
        sm_id = data.get("sm_id") or data.get("sales_manager_id") or user.pk
        if role == "sales_manager" and str(sm_id) != str(user.pk):
            return err(403, "forbidden_role", "You can only create your own statement.")
        if not data.get("period_start") or not data.get("period_end"):
            return err(422, "validation_failed", "period_start and period_end are required.",
                       {"period_start": ["Required."], "period_end": ["Required."]})
        try:
            if data.get("packs_sold") is not None and not data.get("from_records"):
                stmt = build_statement(sm_id, data["period_start"], data["period_end"],
                                       packs_sold=data.get("packs_sold", 0),
                                       collected_cash=data.get("collected_cash", 0),
                                       target_packs=data.get("target_packs", 0),
                                       allowance_pct=data.get("allowance_pct", "10"),
                                       pack_price=data.get("pack_price"))
            else:
                _tp = resolve_target_packs(sm_id, data["period_start"],
                                           data.get("target_packs"))
                if not _tp:
                    return err(422, "validation_failed",
                               "No sales target is set for this sales manager "
                               "for that month. The MD must set a target first.",
                               {"target_packs": ["No target set for that month."]})
                stmt = statement_from_records(sm_id, data["period_start"], data["period_end"],
                                              target_packs=_tp,
                                              allowance_pct=data.get("allowance_pct", "10"))
        except (KeyError, ValueError) as e:
            return err(422, "validation_failed", str(e)[:200])
        amount = _dec(stmt.get("amount_payable_now") or stmt.get("total_payable"))
        rec = CommissionStatementRecord.objects.create(
            sales_manager_id=int(sm_id), period_start=data["period_start"],
            period_end=data["period_end"], statement=stmt, amount_payable=amount,
            created_by_id=user.pk)
        _notify("commission_payable", actor=user, sender=user, receiver=None,
                extra_roles=("md",), reference=f"api:commission-statements:{rec.pk}",
                dedupe_suffix="created", payload={"resource": "commission-statements"})
        return ok(_commission_out(rec, role), 201)
    if method == "GET" and pid is None:
        qs = CommissionStatementRecord.objects.all()
        if role == "sales_manager":
            qs = qs.filter(sales_manager_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_commission_out(r, role) for r in qs[:200]])
    rec = CommissionStatementRecord.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if rec is None:
        return err(404, "not_found", "Commission statement not found.")
    if role == "sales_manager" and rec.sales_manager_id != user.pk:
        return err(403, "forbidden_role", "You can only see your own statement.")
    action = ep["path"].rstrip("/").split("/")[-1]
    if method == "GET":
        return ok(_commission_out(rec, role))
    if action == "approve":
        if rec.status != "pending":
            return err(409, "invalid_transition", f"Statement is already {rec.status}.",
                       {"current_status": [rec.status]})
        rec.status = "approved"; rec.approved_by_id = user.pk
        rec.approved_at = timezone.now(); rec.decision_note = data.get("note", "")[:300]
        rec.save()
    elif action == "reject":
        if rec.status != "pending":
            return err(409, "invalid_transition", f"Statement is already {rec.status}.",
                       {"current_status": [rec.status]})
        rec.status = "rejected"; rec.approved_by_id = user.pk
        rec.approved_at = timezone.now(); rec.decision_note = data.get("note", "")[:300]
        rec.save()
    elif action == "pay":
        if rec.status != "approved":
            return err(409, "invalid_transition",
                       "Only an MD-approved statement can be paid.",
                       {"current_status": [rec.status]})
        rec.status = "paid"; rec.paid_by_id = user.pk; rec.paid_at = timezone.now()
        rec.payment_method = str(data.get("method") or data.get("payment_method") or "")[:20]
        rec.payment_reference = str(data.get("reference") or data.get("payment_reference") or "")[:120]
        rec.save()
        sm = A.user_model().objects.filter(pk=rec.sales_manager_id).first()
        _notify("commission_paid", actor=user, sender=user, receiver=sm,
                extra_users=(sm,) if sm else (),
                reference=f"api:commission-statements:{rec.pk}",
                dedupe_suffix="paid", payload={"resource": "commission-statements"})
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
    """App paths POST /commissions/approve|pay/ {sm_id, period_start,
    period_end, amount}. Server recomputes/finds the persisted statement;
    the client-sent amount is never trusted as the payable figure."""
    sm_id = data.get("sm_id") or data.get("sales_manager_id")
    if not sm_id or not data.get("period_start") or not data.get("period_end"):
        return err(422, "validation_failed",
                   "sm_id, period_start and period_end are required.",
                   {"sm_id": ["Required."], "period_start": ["Required."],
                    "period_end": ["Required."]})
    rec = (CommissionStatementRecord.objects
           .filter(sales_manager_id=int(sm_id), period_start=data["period_start"],
                   period_end=data["period_end"])
           .exclude(status="rejected").order_by("-id").first())
    if action == "approve":
        if rec is not None and rec.status == "paid":
            return err(409, "invalid_transition", "Statement is already paid.",
                       {"current_status": ["paid"]})
        if rec is None:
            from .commission_api import statement_from_records
            try:
                _tp = resolve_target_packs(sm_id, data["period_start"],
                                           data.get("target_packs"))
                if not _tp:
                    return err(422, "validation_failed",
                               "No sales target is set for this sales manager "
                               "for that month. The MD must set a target first.",
                               {"target_packs": ["No target set for that month."]})
                stmt = statement_from_records(
                    int(sm_id), data["period_start"], data["period_end"],
                    target_packs=_tp,
                    allowance_pct=data.get("allowance_pct", "10"))
            except (KeyError, ValueError) as e:
                return err(422, "validation_failed", str(e)[:200])
            rec = CommissionStatementRecord.objects.create(
                sales_manager_id=int(sm_id), period_start=data["period_start"],
                period_end=data["period_end"], statement=stmt,
                amount_payable=_dec(stmt.get("amount_payable_now")
                                    or stmt.get("total_payable")),
                created_by_id=user.pk)
        if rec.status == "pending":
            rec.status = "approved"; rec.approved_by_id = user.pk
            rec.approved_at = timezone.now()
            rec.decision_note = str(data.get("note") or "")[:300]
            rec.save()
        return ok(_commission_out(rec, role))
    # pay: only an approved statement; already-paid is a safe no-op retry.
    if rec is None or rec.status == "pending":
        return err(409, "invalid_transition",
                   "Approve the commission statement before paying it.",
                   {"current_status": [rec.status if rec else "none"]})
    if rec.status == "approved":
        rec.status = "paid"; rec.paid_by_id = user.pk; rec.paid_at = timezone.now()
        rec.payment_method = str(data.get("method") or data.get("payment_method") or "")[:20]
        rec.payment_reference = str(data.get("reference")
                                    or data.get("payment_reference") or "")[:120]
        rec.save()
        sm = A.user_model().objects.filter(pk=rec.sales_manager_id).first()
        _notify("commission_paid", actor=user, sender=user, receiver=sm,
                extra_users=(sm,) if sm else (),
                reference=f"api:commission-statements:{rec.pk}",
                dedupe_suffix="paid", payload={"resource": "commission-statements"})
    return ok(_commission_out(rec, role))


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
    if obj.status != "pending":
        return err(409, "invalid_transition", f"Delivery is already {obj.status}.",
                   {"current_status": [obj.status]})
    obj.status = "rejected"; obj.confirmed_at = timezone.now()
    obj.confirm_note = str(data.get("note") or data.get("reason") or "")[:2000]
    obj.confirmed_by_name = getattr(user, "full_name", "") or ""
    obj.save(update_fields=["status", "confirmed_at", "confirm_note", "confirmed_by_name"])
    sender = A.user_model().objects.filter(pk=obj.recorded_by_id).first()
    _notify("warehouse_not_verified", actor=user, sender=sender, receiver=user,
            extra_users=(sender,) if sender else (),
            reference=f"api:warehouse-deliveries:{obj.pk}", dedupe_suffix="rejected",
            payload={"resource": "warehouse-deliveries", "action": "reject"})
    return ok(serialize(obj, role))


def direct_sale_decision(user, role, data, pid, approve):
    model = _model("sales.DirectSalePayment")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Direct sale not found.")
    if obj.status != "pending_md":
        return err(409, "invalid_transition", f"Direct sale is already {obj.status}.",
                   {"current_status": [obj.status]})
    obj.status = "confirmed" if approve else "rejected"
    obj.confirmed_by_id = user.pk; obj.confirmed_at = timezone.now()
    if data.get("note") or data.get("md_notes"):
        obj.md_notes = str(data.get("note") or data.get("md_notes"))
    obj.save(update_fields=["status", "confirmed_by", "confirmed_at", "md_notes"])
    sender = A.user_model().objects.filter(pk=obj.recorded_by_id).first()
    _notify("direct_sale_recorded", actor=user, sender=sender, receiver=sender,
            extra_users=(sender,) if sender else (),
            reference=f"api:direct-sales:{obj.pk}",
            dedupe_suffix=f"decision:{obj.status}",
            payload={"resource": "direct-sales", "decision": obj.status})
    return ok(serialize(obj, role))


def expense_decision(user, role, data, pid, approve):
    model = _model("pricing.OperationalExpense")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Expense not found.")
    if obj.recorded_by_id == user.pk:
        return err(403, "forbidden_role",
                   "The person who recorded an expense cannot decide it. The other of MD/GM must decide.")
    if obj.status != "pending":
        return err(409, "invalid_transition", f"Expense is already {obj.status}.",
                   {"current_status": [obj.status]})
    obj.status = "approved" if approve else "rejected"
    obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
    obj.decision_note = str(data.get("note") or "")[:300]
    obj.save(update_fields=["status", "decided_by", "decided_at", "decision_note"])
    sender = A.user_model().objects.filter(pk=obj.recorded_by_id).first()
    _notify("expense_approval_needed", actor=user, sender=sender, receiver=sender,
            extra_users=(sender,) if sender else (),
            reference=f"api:expenses:{obj.pk}", dedupe_suffix=f"decision:{obj.status}",
            payload={"resource": "expenses", "decision": obj.status})
    return ok(serialize(obj, role))


def sales_dispute_resolve(request, user, role, data, pid):
    model = _model("bag_stock.SalesGoodsHandover")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Sales handover not found.")
    bad = _signing(data, user, request)
    if bad:
        return bad
    if obj.status != "disputed":
        return err(409, "invalid_transition",
                   "Only a disputed sales handover can be resolved.",
                   {"current_status": [obj.status]})
    outcome = str(data.get("outcome") or data.get("decision") or "resolved").lower()
    obj.status = "returned" if outcome in ("returned", "return") else \
        "received" if outcome in ("received", "accept", "accepted") else "resolved"
    obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
    if data.get("note") or data.get("reason"):
        obj.reason = str(data.get("note") or data.get("reason"))[:300]
    obj.save(update_fields=["status", "decided_by", "decided_at", "reason"])
    parties = [A.user_model().objects.filter(pk=x).first()
               for x in (obj.sent_by_id, obj.recipient_id)]
    parties = tuple(p for p in parties if p)
    _notify("handover_accepted", actor=user, sender=parties[0] if parties else None,
            receiver=parties[-1] if parties else None, extra_users=parties,
            reference=f"api:sales-handovers:{obj.pk}", dedupe_suffix="resolved",
            payload={"resource": "sales-handovers", "action": "resolve"})
    return ok(serialize(obj, role))


def money_confirm(user, role, data, pid):
    model = _model("commerce.MoneyHandover")
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Money handover not found.")
    if obj.recipient_id != user.pk and role != "md":
        return err(403, "wrong_receiver", "Only the named receiver can confirm this money.")
    received = money_received_total(obj.pk)
    if obj.status == "confirmed":
        return ok({**serialize(obj, role), "received_total": format(received.quantize(Decimal("0.01")), "f")})
    if received < _dec(obj.amount):
        return err(409, "invalid_transition",
                   "Receipts do not yet cover the full amount sent.",
                   {"current_status": [obj.status], "received_total": [format(received.quantize(Decimal("0.01")), "f")],
                    "amount": [format(_dec(obj.amount), "f")]})
    obj.status = "confirmed"; obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
    obj.save(update_fields=["status", "reason", "decided_by", "decided_at"])
    return ok({**serialize(obj, role), "received_total": format(received.quantize(Decimal("0.01")), "f")})


def money_received_total(handover_id):
    Receipt = _model("commerce.MoneyHandoverReceipt")
    if Receipt is None:
        return Decimal("0")
    v = Receipt.objects.filter(handover_id=handover_id).aggregate(t=Sum("amount"))["t"]
    return _dec(v or 0)


# ---------------------------------------------------------------- G12
def staff_edit(user, role, data, pid):
    User = A.user_model()
    u = User.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if u is None:
        return err(404, "not_found", "Staff member not found.")
    if data.get("role") and data["role"] not in ("md", "manager", "sales_manager",
                                                 "production_officer", "store_officer"):
        return err(422, "validation_failed", "Unknown role.", {"role": ["Unknown role."]})
    if data.get("store_type") not in (None, "", "raw", "finished"):
        return err(422, "validation_failed", "Unknown store type.", {"store_type": ["Use raw or finished."]})
    if data.get("sales_user_type") not in (None, "", "promoter", "driver"):
        return err(422, "validation_failed", "Unknown sales user type.",
                   {"sales_user_type": ["Use promoter or driver."]})
    if data.get("username") and data["username"] != u.username and \
            User.objects.filter(username=data["username"]).exists():
        return err(409, "username_taken", "Username already exists.")
    for f in ("username", "full_name", "role", "store_type", "sales_user_type", "notes"):
        if f in data:
            setattr(u, f, data[f] or None if f in ("store_type", "sales_user_type") else data[f])
    u.save()
    _notify("staff_changed", actor=user, sender=user, receiver=u, extra_users=(u,),
            extra_roles=("md",), reference=f"api:staff:{u.pk}",
            dedupe_suffix=f"edited:{timezone.now().isoformat()}",
            payload={"action": "edited", "username": u.username})
    return ok({**A.public_user(u), "store_type": u.store_type,
               "sales_user_type": u.sales_user_type, "notes": u.notes})


def staff_delete(user, role, data, pid):
    User = A.user_model()
    u = User.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if u is None:
        return err(404, "not_found", "Staff member not found.")
    if u.pk == user.pk:
        return err(409, "invalid_transition", "You cannot delete your own account.")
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
    att = Attachment.objects.filter(pk=pid).first()
    if att is None:
        return err(404, "not_found", "Attachment not found.")
    if att.owner_id != user.pk and role not in ("md", "gm"):
        return err(403, "forbidden_role",
                   "Only the uploader, MD or GM can view this attachment.")
    if not download:
        return ok({"id": str(att.id), "filename": att.filename,
                   "content_type": att.content_type, "size_bytes": att.size_bytes,
                   "owner_id": att.owner_id, "private": True, "locked": True})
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
]


def receipt_lookup(code):
    """Generic records first, then synthesized <XXX>-<id> bound references."""
    rec = ApiRecord.objects.filter(reference=code).first()
    if rec:
        p = rec.payload or {}
        return {"reference": rec.reference, "status": rec.status,
                "quantity": p.get("quantity") or p.get("qty"),
                "date": p.get("date") or rec.created_at.date().isoformat()}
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
        qty = None
        for f in ("packs", "bags", "quantity", "num_bags", "qty_sold", "qty_given",
                  "issued_bags", "qty_sacks"):
            if getattr(obj, f, None) is not None:
                qty = getattr(obj, f)
                break
        d = getattr(obj, "date", None) or (obj.created_at.date()
                                           if getattr(obj, "created_at", None) else None)
        return {"reference": f"{prefix}-{pk}",
                "status": getattr(obj, "status", "recorded"),
                "quantity": qty, "date": d.isoformat() if d else None}
    return None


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
        writer.writerow(["source", "id", "date", "buyer", "material", "packs_or_qty",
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
        writer.writerow(["id", "date", "warehouse_id", "delivery_name", "supply_to",
                         "material", "quantity", "status"])
        n = 0
        for s in ranged(_model("finished_store.WarehouseDelivery").objects.all()).order_by("date", "id")[:5000]:
            writer.writerow([s.pk, s.date, s.warehouse_id, s.delivery_name, s.supply_to,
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


# ---------------------------------------------------------------- G6/G7
def review_record(user, role, data, pid, label):
    model = _model(label)
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Record not found.")
    decision = str(data.get("decision") or data.get("review_status") or "").lower()
    mapping = {"approve": "approved", "approved": "approved", "reject": "rejected",
               "rejected": "rejected", "needs_review": "needs_review",
               "review": "needs_review"}
    if decision not in mapping:
        return err(422, "validation_failed", "decision must be approve, reject or needs_review.",
                   {"decision": ["Use approve, reject or needs_review."]})
    if obj.review_status in ("approved", "rejected"):
        return err(409, "invalid_transition", f"Record is already {obj.review_status}.",
                   {"current_status": [obj.review_status]})
    obj.review_status = mapping[decision]; obj.reviewed_by_id = user.pk
    obj.reviewed_at = timezone.now(); obj.review_note = str(data.get("note") or "")[:300]
    obj.save(update_fields=["review_status", "reviewed_by", "reviewed_at", "review_note"])
    officer = A.user_model().objects.filter(pk=obj.officer_id).first()
    _notify("production_recorded", actor=user, sender=officer, receiver=officer,
            extra_users=(officer,) if officer else (),
            reference=f"api:review:{label}:{obj.pk}",
            dedupe_suffix=f"review:{obj.review_status}",
            payload={"resource": label, "decision": obj.review_status})
    return ok(serialize(obj, role))


def review_status(role, pid, label):
    model = _model(label)
    obj = model.objects.filter(pk=pid).first() if str(pid).isdigit() else None
    if obj is None:
        return err(404, "not_found", "Record not found.")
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
        return err(422, "validation_failed", "decision must be approve or reject.",
                   {"decision": ["Use approve or reject."]})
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
    if path == "/api/v1/staff/{id}/" and method in ("PATCH", "PUT", "POST"):
        return staff_edit(user, role, data, pid)
    if path == "/api/v1/staff/{id}/delete/" or \
            (path == "/api/v1/staff/{id}/" and method == "DELETE"):
        return staff_delete(user, role, data, pid)
    if path == "/api/v1/attachments/{id}/download/":
        return attachment_download(user, role, pid, download=True)
    if path == "/api/v1/attachments/{id}/":
        return attachment_download(user, role, pid, download=False)
    if path == "/api/v1/exports/" and method == "GET":
        return ok([serialize(j, role) for j in ExportJob.objects.order_by("-id")[:100]])
    if path == "/api/v1/exports/{id}/download/":
        job = ExportJob.objects.filter(pk=pid).first() if str(pid).isdigit() else None
        if job is None:
            return err(404, "not_found", "Export not found.")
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
                                                 "machines", "products", "pack-sizes"):
        return generic_update(user, role, data, pid, ep["resource"])
    if path == "/api/v1/customers/{id}/" and method == "GET":
        rec = ApiRecord.objects.filter(kind="customers", pk=pid).first() if str(pid).isdigit() else None
        if rec is None:
            return err(404, "not_found", "Customer not found.")
        out = serialize(rec, role)
        bal = [c for c in AG.customer_balances()["customers"] if c["customer_id"] == rec.pk]
        out["outstanding_balance"] = bal[0]["outstanding_balance"] if bal else "0.00"
        return ok(out)
    if path == "/api/v1/team-members/{id}/" and method == "PATCH":
        return bound_update(user, role, data, pid, "sales.SalesPerson",
                            ("name", "channel", "phone", "status", "notes"))
    if path == "/api/v1/warehouses/{id}/" and method == "PATCH":
        return bound_update(user, role, data, pid, "finished_store.Warehouse",
                            ("name", "state", "is_active"))
    return None
