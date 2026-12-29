"""Generic serialization. Hard rules: never emit password material, profit/
margin, or (to non-MD) landed cost; flag/loss fields only for md/gm
(brief 5.10, Phase 0 answer 3). Money/weights stay strings via Decimal str."""
import datetime, decimal, uuid
from django.db import models

ALWAYS_HIDE = {"password", "password_hash", "plain_password", "profit", "margin",
               "profit_margin", "gross_profit", "net_profit", "public_key", "pin_hash",
               "challenge_sha256", "expected_signature_sha256", "key_fingerprint", "csv_text",
               "push_token", "jti_hash", "refresh_token", "access_token",
               "signing_secret", "device_secret", "secret_key", "api_key",
               # Milling has no machine field and warehouse deliveries are
               # typed-name only: neither identifier reaches staff output.
               "machine", "machine_id", "warehouse_id", "biometric_enabled"}
MD_ONLY = {"landed_cost", "landed_cost_per_bag", "cost_per_bag", "total_cost"}
MANAGER_ONLY = {"flag_level", "counts_differ", "flag_reason", "loss_pct", "loss_kg", "loss_weight_kg",
                "expected_loss_pct", "normal_max_loss_pct", "warning_max_loss_pct",
                "max_loss_pct"}


def _val(v):
    if isinstance(v, decimal.Decimal): return format(v, "f")
    if isinstance(v, (datetime.datetime, datetime.date)): return v.isoformat()
    if isinstance(v, uuid.UUID): return str(v)
    if isinstance(v, models.Model): return v.pk
    return v


def _clean(v, role):
    if isinstance(v, dict):
        return {k: _clean(val, role) for k, val in v.items()
                if k not in ALWAYS_HIDE
                and not (k in MD_ONLY and role != "md")
                and not (k in MANAGER_ONLY and role not in ("md", "gm"))}
    if isinstance(v, list): return [_clean(x, role) for x in v]
    return _val(v)

LABELS = {"pending": "Pending", "waiting": "Waiting",
          "pending_md": "Waiting for MD", "pending_gm": "Waiting for GM",
          "received": "Part received", "in_progress": "In Progress",
          "needs_review": "Needs review", "returned_confirmed": "Return confirmed",
          "confirm_return": "Confirm return", "recorded": "Recorded",
          "normal": "Normal", "full": "Paid in full", "part": "Part paid",
          "partial": "Part paid", "partially_received": "Part received",
          "closed": "Closed", "accepted": "Accepted", "confirmed": "Confirmed",
          "completed": "Completed",
          "rejected": "Rejected", "returned": "Returned",
          "disputed": "Disputed", "resolved": "Resolved",
          "approved": "Approved", "active": "Active",
          "suspended": "Suspended", "dismissed": "Dismissed",
          "cash": "Cash", "transfer": "Transfer", "mixed": "Cash and transfer",
          "wheat": "Wheat", "maize": "Maize", "promoter": "Promoter",
          "driver": "Driver", "morning": "Morning",
          "afternoon": "Afternoon", "night": "Night",
          "sales_to_gm": "Sales manager to GM", "gm_to_md": "GM to MD",
          "exact": "Exact", "shortfall": "Shortfall", "over": "Over",
          "warning": "Warning", "critical": "Critical", "ok": "Normal",
          "final": "Final", "raw": "Raw store", "finished": "Finished store",
          "pending_count": "Waiting for count",
          "pending_md_review": "Waiting for MD",
          "recount_requested": "Recount requested", "applied": "Applied",
          "assign": "Assign", "change": "Change", "swap": "Swap",
          "remove_role": "Remove role", "remove_staff": "Remove staff",
          "resolve_conflict": "Resolve conflict",
          "signed_out": "Signed out", "ready": "Ready",
          "closed_with_shortage": "Closed with shortage"}


def plain_label(value):
    v = str(value or "").strip()
    return LABELS.get(v.lower(), v.replace("_", " ").strip().title())


def _plain_note(note):
    """Strip legacy [warning]/[critical]/[ok] tier prefixes for staff."""
    import re
    return re.sub(r"^\s*\[(warning|critical|ok|needs_review)\]\s*",
                  "", str(note or ""), flags=re.I).strip()


def _tier_of(note, review_status=""):
    import re
    m = re.match(r"^\s*(?:\[(warning|critical)\]|(warning|critical)\s*:)",
                 str(note or ""), flags=re.I)
    if m:
        return (m.group(1) or m.group(2)).lower()
    return "needs_review" if review_status == "needs_review" else "ok"


def _add_labels(out):
    for field in ("status", "material", "material_type", "payment_status",
                  "payment_method", "payment_type", "review_status",
                  "flag_level", "channel", "member_type", "route", "method",
                  "confirmation_flag", "cost_status", "shift", "store_type",
                  "sales_user_type", "return_type", "action", "kind",
                  "product_size"):
        if out.get(field) not in (None, ""):
            out.setdefault(field + "_label", plain_label(out[field]))
    if out.get("unit") not in (None, ""):
        out["unit_label"] = "₦" if str(out["unit"]).lower() in (
            "naira", "ngn", "₦") else plain_label(out["unit"])
    return out



RECORD_TYPES = {
    "ReportedSale": "reported-sales", "MoneyHandover": "money-handovers",
    "DirectSalePayment": "direct-sales",
    "ProductionTransfer": "production-handovers",
    "FinishedHandover": "finished-handovers",
    "SalesGoodsHandover": "sales-handovers",
    "CleaningJob": "cleaning-jobs", "RawMaterialReceipt": "raw-receipts",
    "WarehouseDelivery": "warehouse-deliveries",
    "MillingRecord": "milling-records",
    "PackagingRecord": "packaging-records",
    "BranReceipt": "bran-receipts", "BrandSale": "bran-sales",
    "MoneyCorrectionRequest": "money-corrections",
    "SalesDistributionRecord": "distributions",
    "SalesResult": "team-sales", "OperationalExpense": "expenses",
    "BranCollection": "bran-collections",
    "RecordCorrection": "record-corrections",
    "SalesTarget": "targets", "PriceConfig": "prices",
    "PackagingCostConfig": "cost-rates", "AuditLog": "audit",
    "User": "staff", "Attachment": "attachments",
    "FinishedStoreCount": "store-counts",
}


def _user_name(uid):
    if not uid:
        return ""
    try:
        from accounts.models import User as _AcctUser
        u = _AcctUser.objects.filter(pk=uid).first()
        return ((getattr(u, "full_name", "") or u.username) if u else "")
    except Exception:
        return ""


def _dec_or_none(v):
    try:
        return decimal.Decimal(str(v)) if v is not None else None
    except Exception:
        return None

def serialize(obj, role=None, user=None):
    if obj is None: return None
    if isinstance(obj, dict): return _add_labels(_clean(obj, role))
    out = {}
    for f in obj._meta.concrete_fields:
        name = f.name
        if name in ALWAYS_HIDE: continue
        if name in MD_ONLY and role != "md": continue
        if name in MANAGER_ONLY and role not in ("md", "gm"): continue
        out[name] = _val(getattr(obj, f.attname))
    # ApiRecord payload is the resource body for generic kinds
    if obj.__class__.__name__ == "ApiRecord":
        merged = dict(obj.payload or {})
        merged.update({k: out[k] for k in ("id", "kind", "reference", "status", "parent_id", "created_at")})
        merged["generic_record"] = True
        merged["record_type"] = obj.kind
        merged["resource"] = obj.kind
        from .qr import payload_for_obj
        merged["qr_payload"] = payload_for_obj(obj)
        _uid = getattr(user, "pk", user)
        _owner = getattr(obj, "owner_id", None)
        merged["direction"] = ("outgoing" if _uid and _uid == _owner
                               else "oversight")
        _st = str(obj.status or "recorded")
        if _st in ("pending", "needs_review", "partially_received") and \
                obj.kind == "stock-adjustments" and role == "md":
            merged["viewer_status"] = "waiting"
            merged["status_label"] = "Waiting"
        elif _st == "pending_gm":
            merged["viewer_status"] = "waiting" if role == "gm" else "pending"
            merged["status_label"] = "Waiting" if role == "gm" else "Pending"
        elif _st == "pending_md":
            merged["viewer_status"] = "waiting" if role == "md" else "pending"
            merged["status_label"] = ("Waiting for MD" if role == "md"
                                      else "Pending")
        elif _st in ("pending", "needs_review"):
            merged["viewer_status"] = _st
            merged["status_label"] = plain_label(_st)
        else:
            merged["viewer_status"] = _st
            merged["status_label"] = plain_label(_st)
        if "review_note" in merged:
            merged["review_note"] = _plain_note(merged["review_note"])
        return _add_labels(_clean(merged, role))
    if obj.__class__.__name__ == "Notification":
        _pl = obj.payload or {}
        out["resource"] = _pl.get("resource", "")
        out["record_id"] = _pl.get("record_id")
        out["action"] = _pl.get("action", "")
        try:
            from .notifications import (notification_needs_action,
                                        notification_record_status)
            out["needs_action"] = notification_needs_action(obj)
            out["record_status"] = notification_record_status(obj)
            out["decided"] = bool(
                obj.kind and out["record_status"] is not None
                and not out["needs_action"])
        except Exception:
            out["needs_action"] = False
            out["decided"] = False
    if "expected_company_amount" in out and "commission_amount" in out:
        out["gross_amount"] = out.get("total") or out.get("total_sale_value")
        out["commission_retained"] = out["commission_amount"]
    if obj.__class__.__name__ == "WarehouseDelivery":
        # Typed warehouse_name is the name everywhere; the FK id is
        # legacy/optional and null for typed-name deliveries.
        _typed = (getattr(obj, "warehouse_name", "") or "").strip()
        if not _typed and getattr(obj, "warehouse_id", None):
            try:
                _typed = obj.warehouse.name
            except Exception:
                _typed = ""
        out["warehouse_name"] = _typed
        out.pop("warehouse", None)
        out["receiver_name"] = obj.supply_to
        out["receiver_phone"] = obj.supply_to_phone
    if obj.__class__.__name__ == "DirectSalePayment":
        try:
            _paid = decimal.Decimal(str(obj.total_received)).quantize(
                decimal.Decimal("0.01"))
        except Exception:
            _paid = (obj.amount_received_cash or 0) + \
                (obj.amount_received_transfer or 0)
        out["amount_paid"] = format(_paid, "f")
        out["payment_method"] = (
            "cash" if obj.amount_received_cash and not obj.amount_received_transfer
            else "transfer" if obj.amount_received_transfer and not obj.amount_received_cash
            else "mixed" if obj.amount_received_cash and obj.amount_received_transfer
            else None)
        # Completed on save; payment shown separately (Partial + owing).
        out["status"] = "completed"
        _owing = obj.balance or 0
        out["payment_status"] = "partial" if _owing > 0 else "full"
        out["payment_status_label"] = "Partial" if _owing > 0 else "Full"
        out["outstanding_balance"] = format(_owing, ".2f")
        out["price_locked"] = True
    # Owner 2026-12-26: a corrected record shows edited with old + new
    # values on the same receipt.
    _CORRECTION_RESOURCES = {
        "MillingRecord": "milling-records",
        "PackagingRecord": "packaging-records",
        "CleaningJob": "cleaning-jobs",
        "ProductionTransfer": "production-handovers",
        "FinishedHandover": "finished-handovers",
        "SalesGoodsHandover": "sales-handovers",
        "OperationalExpense": "expenses",
        "ReportedSale": "reported-sales",
        "MoneyHandover": "money-handovers",
        "BranCollection": "bran-collections",
        "RawMaterialReceipt": "raw-receipts",
        "DirectSalePayment": "direct-sales",
        "SalesDistributionRecord": "distributions",
        "WarehouseDelivery": "warehouse-deliveries",
        "BranReceipt": "bran-receipts",
    }
    _res = _CORRECTION_RESOURCES.get(obj.__class__.__name__)
    if _res and obj.pk:
        try:
            from .models import RecordCorrection
            _applied = list(RecordCorrection.objects.filter(
                resource=_res, record_id=obj.pk,
                status="applied").order_by("id"))
            if _applied:
                out["edited"] = True
                def _nm(uid):
                    if not uid:
                        return ""
                    from django.contrib.auth import get_user_model
                    _u = get_user_model().objects.filter(pk=uid).first()
                    return ((getattr(_u, "full_name", "") or _u.username)
                            if _u else "")
                out["corrections"] = [{
                    "id": c.pk, "old_values": c.old_values,
                    "new_values": c.new_values,
                    "proposed_fields": c.proposed_fields or {},
                    "reason": c.reason,
                    "requested_by": c.requested_by_id,
                    "requested_by_name": _nm(c.requested_by_id),
                    "other_party_id": c.other_party_id,
                    "other_party_name": _nm(c.other_party_id),
                    "discussed_with_receiver":
                        bool(c.discussed_with_receiver),
                    "decided_by": c.decided_by_id,
                    "decided_by_name": _nm(c.decided_by_id),
                    "decided_at": c.decided_at.isoformat()
                    if c.decided_at else None,
                    "decision_note": c.decision_note,
                    "md_decision": c.status,
                    "applied_by": c.applied_by_id,
                    "applied_by_name": _nm(c.applied_by_id),
                    "applied_at": c.applied_at.isoformat()
                    if c.applied_at else None,
                } for c in _applied]
        except Exception:
            pass
    # Sarah 2026-12-29 generic receipt fields on every handover/sale.
    _cls = obj.__class__.__name__
    if _cls in ("ProductionTransfer", "FinishedHandover",
                "SalesGoodsHandover", "MoneyHandover", "BranCollection",
                "WarehouseDelivery", "CleaningJob"):
        out.setdefault("receipt_number",
                       out.get("reference") or f"{_cls[:3].upper()}-{obj.pk}")
        _sender_id = next((getattr(obj, a, None) for a in (
            "sender_id", "sent_by_id", "recorded_by_id", "issued_by_id")
            if getattr(obj, a, None)), None)
        if _sender_id:
            try:
                from django.contrib.auth import get_user_model
                _su = get_user_model().objects.filter(pk=_sender_id).first()
                out["sender_name"] = ((getattr(_su, "full_name", "") or _su.username)
                                      if _su else "")
                out["sender_id"] = _sender_id
            except Exception:
                out["sender_name"] = ""
        _mat = getattr(obj, "material", None) or getattr(
            obj, "material_type", None)
        if _mat:
            out.setdefault("material", _mat)
        _sent = next((getattr(obj, a, None) for a in (
            "bags", "packs", "quantity", "amount", "issued_bags")
            if getattr(obj, a, None) is not None), None)
        _recv = next((getattr(obj, a, None) for a in (
            "received_bags", "received_packs", "received_quantity",
            "confirmed_bags") if getattr(obj, a, None) is not None), 0)
        if _sent is not None:
            try:
                _remaining = _sent - (_recv or 0) - (
                    getattr(obj, "shortage_qty", 0) or 0)
            except Exception:
                _remaining = _sent
            out["quantity"] = _remaining
            out["remaining_quantity"] = _remaining
            out["sent_quantity"] = _sent
            out["received_quantity"] = _recv or 0
    if _cls == "ReportedSale":
        out["expected_total"] = out.get("total")
        out["customer_name"] = obj.buyer
        out["customer_phone"] = getattr(obj, "customer_phone", "") or ""
    if _cls == "DirectSalePayment":
        out["expected_total"] = out.get("total_sale_value")
        out["customer_name"] = obj.buyer_name
    # App shortage aliases (integration 2026-12-29).
    _sq = getattr(obj, "shortage_qty", None)
    if _sq is not None or getattr(obj, "status", "") == \
            "closed_with_shortage":
        out["shortage_confirmed"] = bool(
            (_sq or 0) > 0
            or getattr(obj, "status", "") == "closed_with_shortage")
        out["shortage_quantity"] = _sq or 0
        out["missing_quantity"] = _sq or 0
    if _cls == "SalesDistributionRecord":
        try:
            from django.db.models import Sum as _Sum
            _agg = obj.results.filter(is_corrected=False).aggregate(
                sold=_Sum("qty_sold"), returned=_Sum("qty_returned"))
            out["qty_sold"] = _agg["sold"] or 0
            out["qty_returned"] = _agg["returned"] or 0
            from .team_sales import distribution_remaining as _dr
            _rem = _dr(obj)
            out["remaining_quantity"] = format(_rem, "f")
            out["remaining_packs"] = format(_rem, "f")
        except Exception:
            pass
    # Stage 4 plain labels / flag fields (never "Pending Md").
    _LABELS = {"pending": "Pending", "waiting": "Waiting",
               "pending_md": "Waiting for MD", "pending_gm": "Waiting for GM",
               "received": "Part received", "in_progress": "In Progress",
               "needs_review": "Needs review", "returned_confirmed": "Return confirmed",
               "confirm_return": "Confirm return", "recorded": "Recorded",
               "normal": "Normal", "full": "Paid in full", "part": "Part paid",
               "partial": "Part received", "closed": "Closed",
               "closed_with_shortage": "Closed with shortage"}
    if obj.__class__.__name__ == "CleaningJob":
        _returns = list(obj.returns.order_by("date", "id")) if obj.pk else []
        _ret = sum(r.clean_bags for r in _returns)
        out["reference"] = f"CLN-{obj.pk}"
        out["sent_bags"] = obj.issued_bags
        out["quantity_sent"] = obj.issued_bags
        out["total_received"] = _ret
        out["returned_bags"] = _ret
        out["shortfall_bags"] = max((obj.issued_bags or 0) - _ret, 0)
        out["over_received_bags"] = max(_ret - (obj.issued_bags or 0), 0)
        out["difference_bags"] = _ret - (obj.issued_bags or 0)
        out["counts_differ"] = bool(obj.counts_differ or _ret > (obj.issued_bags or 0) or
                                    (obj.status == "closed" and _ret != obj.issued_bags))
        out["returns"] = [{
            "id": r.pk, "clean_bags": r.clean_bags,
            "quantity_received": r.clean_bags,
            "date": r.date.isoformat() if r.date else None,
            "is_final": bool(r.is_final),
            "return_type": "final" if r.is_final else "partial",
            "return_type_label": "Final" if r.is_final else "Partial",
            "reason": getattr(r, "reason", "") or "",
            "received_by": r.received_by_id,
            "received_by_name": _user_name(r.received_by_id),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in _returns]
    if obj.__class__.__name__ in ("MillingRecord", "PackagingRecord"):
        _note = getattr(obj, "review_note", "") or ""
        if obj.__class__.__name__ == "PackagingRecord":
            # Packaging tier removed (owner 2026-12-27): flour is locked
            # packs x pack size, so packaging is always normal, even
            # for legacy rows flagged under the old tier.
            _lvl = "ok"
            out["review_status"] = "normal"
            out["flag_level"] = "normal"
        else:
            _lvl = _tier_of(_note, obj.review_status)
            if obj.review_status in ("approved", "rejected", "normal",
                                     "pending"):
                _lvl = "ok"
            out["flag_level"] = _lvl
            if obj.review_status == "pending":
                out["review_status"] = "normal"
        out["flagged_for_gm"] = _lvl == "warning"
        out["flagged_for_md"] = _lvl == "critical"
        out["review_note"] = _plain_note(_note)
    if obj.__class__.__name__ == "MoneyHandover":
        out["expected_basis"] = "cumulative_outstanding"
        out["expected_label"] = "Expected (all outstanding sales)"
        out["expected_note"] = ("Expected is all outstanding company money "
                                "from this sender, not only the last sale.")
    # ---- integration 2026-12-29b additive fields ----
    _cls2 = obj.__class__.__name__
    out["record_type"] = RECORD_TYPES.get(_cls2, _cls2)
    out.setdefault("resource", out["record_type"])
    if _cls2 in ("SalesDistributionRecord", "SalesResult"):
        try:
            out["sales_person_name"] = obj.sales_person.name
        except Exception:
            out["sales_person_name"] = ""
    if _cls2 == "ReportedSale":
        _paid = _dec_or_none(obj.amount_paid)
        try:
            from django.db.models import Sum as _S2
            _pay_sum = obj.customer_payments.aggregate(
                n=_S2("amount"))["n"]
            if _pay_sum is not None:
                _paid = max(_paid or decimal.Decimal("0"),
                            decimal.Decimal(str(_pay_sum)))
        except Exception:
            pass
        # Unknown stays null, never zero (legacy blank rows).
        out["amount_paid"] = (format(_paid, "f")
                              if _paid is not None else None)
        out["balance"] = (format(
            decimal.Decimal(str(obj.total or 0)) - _paid, "f")
            if _paid is not None else None)
        out["outstanding_balance"] = out["balance"]
        if _paid is not None and not out.get("payment_status"):
            out["payment_status"] = (
                "full" if _paid >= decimal.Decimal(str(obj.total or 0))
                else "partial")
        # Money-handover link: has this seller sent money after sale?
        try:
            from django.apps import apps as _apps2
            _MH = _apps2.get_model("commerce.MoneyHandover")
            _link = _MH.objects.filter(
                sender_id=obj.recorded_by_id,
                created_at__gte=obj.created_at).order_by("id").first()
            out["money_handover_id"] = _link.pk if _link else None
            out["money_sent_status"] = _link.status if _link else None
            out["money_sent"] = bool(_link)
        except Exception:
            out["money_sent"] = False
    if _cls2 == "DirectSalePayment":
        try:
            from django.apps import apps as _apps2
            _MH = _apps2.get_model("commerce.MoneyHandover")
            _link = _MH.objects.filter(
                sender_id=obj.recorded_by_id, route="gm_to_md",
                created_at__gte=obj.created_at).order_by("id").first()
            out["money_handover_id"] = _link.pk if _link else None
            out["money_sent_status"] = _link.status if _link else None
            out["money_sent"] = bool(_link)
        except Exception:
            out["money_sent"] = False
    if _cls2 == "MoneyHandover":
        _confirmed = decimal.Decimal("0"); _last = None
        try:
            for _r in obj.receipts.order_by("id"):
                if _r.corrections.filter(status="approved").exists():
                    continue
                _confirmed += decimal.Decimal(str(_r.amount or 0))
                _last = _r
        except Exception:
            pass
        _amt = decimal.Decimal(str(obj.amount or 0))
        out["confirmed_amount"] = format(_confirmed, "f")
        out["amount_received"] = format(_confirmed, "f")
        out["received_quantity"] = format(_confirmed, "f")
        out["remaining_quantity"] = format(
            max(_amt - _confirmed, decimal.Decimal("0")), "f")
        out["remaining_amount"] = out["remaining_quantity"]
        out["confirmed_by"] = _last.actor_id if _last else obj.decided_by_id
        out["confirmed_by_name"] = _user_name(out["confirmed_by"])
        out["confirmed_at"] = (
            _last.created_at.isoformat() if _last and _last.created_at
            else obj.decided_at.isoformat() if obj.decided_at else None)
        out["payment_method"] = obj.method
        out["receiver_name"] = _user_name(obj.recipient_id)
        out["received_at"] = out["confirmed_at"]
    if _cls2 in ("ProductionTransfer", "FinishedHandover",
                 "SalesGoodsHandover", "WarehouseDelivery"):
        _recv_qty = next((getattr(obj, a, None) for a in (
            "received_bags", "received_packs", "received_quantity")
            if getattr(obj, a, None) is not None), 0)
        _decider = next((getattr(obj, a, None) for a in (
            "decision_by_id", "decided_by_id", "resolved_by_id",
            "confirmed_by_id") if getattr(obj, a, None)), None)
        out["received_at"] = (
            obj.decided_at.isoformat()
            if getattr(obj, "decided_at", None) and (_recv_qty or 0) > 0
            else getattr(obj, "confirmed_at", None).isoformat()
            if getattr(obj, "confirmed_at", None) and (_recv_qty or 0) > 0
            else None)
        out["confirmed_at"] = out["received_at"]
        out["receiver_name"] = (
            _user_name(_decider) or _user_name(
                getattr(obj, "recipient_id", None))
            or out.get("receiver_name") or "")
        out["received_by_name"] = out["receiver_name"]
    if _cls2 == "FinishedHandover":
        _flagged = int(getattr(obj, "shortage_qty", 0) or 0)
        if obj.status == "disputed" and not _flagged:
            _flagged = max(int(obj.packs or 0)
                           - int(obj.received_packs or 0)
                           - int(obj.returned_packs or 0), 0)
        out["flagged_packs"] = _flagged
        out["packs_affected"] = _flagged
        out["remaining_packs"] = max(
            int(obj.packs or 0) - int(obj.received_packs or 0)
            - int(obj.returned_packs or 0)
            - int(getattr(obj, "shortage_qty", 0) or 0), 0)
    if _cls2 == "SalesGoodsHandover":
        _price = None
        try:
            from .aggregates import _md_pack_price
            from . import auth as _A2
            _recip = _A2.user_model().objects.filter(
                pk=obj.recipient_id).first()
            _channel = ("sales_manager"
                        if _recip and _A2.role_of(_recip)
                        == "sales_manager" else "company")
            _price = _md_pack_price(_channel, obj.material,
                                    obj.pack_size_kg)
        except Exception:
            _price = None
        out["price_per_pack"] = (format(_price, "f")
                                 if _price is not None else None)
        out["unit_price"] = out["price_per_pack"]
        out["value"] = (format(_price * decimal.Decimal(
            str(obj.packs or 0)), "f") if _price is not None else None)
        out["total_value"] = out["value"]
        out["value_basis"] = ("Packs x MD price (gross)"
                              if _price is not None else
                              "Unknown - MD price not set yet")
    if _cls2 == "CleaningJob":
        _final = None
        try:
            _final = obj.returns.filter(is_final=True).order_by(
                "id").last() or (
                obj.returns.order_by("id").last()
                if obj.status in ("closed", "closed_with_shortage")
                else None)
        except Exception:
            _final = None
        out["completed_at"] = (
            _final.created_at.isoformat()
            if _final and _final.created_at else None)
    if _cls2 == "BranCollection":
        _total = _dec_or_none(getattr(obj, "total_amount", None))
        _unit = _dec_or_none(getattr(obj, "unit_price", None))
        if _total is None and _unit is not None:
            _total = _unit * decimal.Decimal(str(obj.bags or 0))
        if _unit is None and _total is not None and obj.bags:
            _unit = _total / decimal.Decimal(str(obj.bags))
        _paid = _dec_or_none(obj.amount_paid)
        out["unit_price"] = format(_unit, "f") if _unit is not None else None
        out["price_per_bag"] = out["unit_price"]
        out["price_per_sack"] = out["unit_price"]
        out["total_amount"] = (format(_total, "f")
                               if _total is not None else None)
        out["total"] = out["total_amount"]
        out["balance"] = (format(_total - (_paid or decimal.Decimal("0")),
                                 "f") if _total is not None else None)
        out["recorded_by_name"] = _user_name(obj.recorded_by_id)
        out["confirmed_by_name"] = _user_name(obj.confirmed_by_id)
    if _cls2 == "BrandSale":
        _paid = (decimal.Decimal(str(obj.amount_cash or 0))
                 + decimal.Decimal(str(obj.amount_transfer or 0)))
        out["unit_price"] = format(
            decimal.Decimal(str(obj.price_per_sack or 0)), "f")
        out["amount_paid"] = format(_paid, "f")
        out["balance"] = format(
            decimal.Decimal(str(obj.total_amount or 0)) - _paid, "f")
    if _cls2 == "OperationalExpense":
        out["payment_method"] = getattr(obj, "tender", "") or None
        out["category"] = getattr(obj, "category", "") or ""
        out["paid_to"] = getattr(obj, "paid_to", "") or ""
        out["tender"] = getattr(obj, "tender", "") or ""
        out["decided_by_name"] = _user_name(obj.decided_by_id)
    if _cls2 == "AuditLog":
        _ref = (f"{obj.object_type} #{obj.object_id}"
                if obj.object_type and obj.object_id else None)
        out["record_reference"] = _ref
        out["reference"] = _ref
        out["entry_id"] = obj.pk
        out["amount"] = None
        out["device"] = None
        out["device_name"] = None
    if _cls2 == "User":
        try:
            from .models import RefreshTokenRecord, Device
            _tok = RefreshTokenRecord.objects.filter(
                user_id=obj.pk).order_by("-created_at").first()
            _dev = Device.objects.filter(user_id=obj.pk).order_by(
                "-last_seen_at").first()
            _seen = max([d for d in (
                _tok.created_at if _tok else None,
                _dev.last_seen_at if _dev else None) if d],
                default=None)
            out["last_sign_in"] = _seen.isoformat() if _seen else None
            out["last_login"] = out["last_sign_in"]
            out["last_seen_at"] = out["last_sign_in"]
        except Exception:
            out["last_sign_in"] = None
        try:
            from .aggregates import custodian_figures
            _cf = custodian_figures(obj.pk)
            out["open_items"] = sum(v for k, v in _cf.items()
                                    if k.endswith("_waiting"))
            out["open_count"] = out["open_items"]
            out["team_packs"] = _cf.get("team_packs")
            out["last_activity"] = _cf.get("last_activity")
            out["records_today"] = _cf.get("records_today")
            out["records_made"] = _cf.get("records_made")
            out["records_count"] = out["records_made"]
        except Exception:
            pass
    if _cls2 == "PackagingCostConfig":
        out["label"] = "Packaging cost"
        out["name"] = "Packaging cost"
    if _cls2 == "RawMaterialReceipt":
        out["delivery_note_number"] = None
        out["purchase_cost_total"] = out.get("total_cost")
        out["purchase_cost_per_bag"] = out.get("cost_per_bag")
        try:
            from django.apps import apps as _apps3
            _Prev = _apps3.get_model("procurement.RawMaterialReceipt")
            _prev = _Prev.objects.filter(
                material_type=obj.material_type,
                cost_status="approved").exclude(pk=obj.pk).order_by(
                "-id").first()
            out["last_cost_per_bag"] = (
                format(_prev.cost_per_bag, "f")
                if _prev and _prev.cost_per_bag is not None else None)
            out["previous_cost"] = out["last_cost_per_bag"]
        except Exception:
            out["last_cost_per_bag"] = None
    # Pending reads differently per viewer: the sender sees Pending,
    # the person who must act sees Waiting.
    _sender_id = next((getattr(obj, a, None) for a in
                       ("sent_by_id", "sender_id", "recorded_by_id",
                        "issued_by_id", "requested_by_id", "officer_id",
                        "owner_id", "created_by_id")
                       if getattr(obj, a, None)), None)
    _receiver_id = next((getattr(obj, a, None) for a in
                         ("recipient_id", "receiver_id")
                         if getattr(obj, a, None)), None)
    _uid = getattr(user, "pk", user)
    out["direction"] = ("outgoing" if _uid and _uid == _sender_id else
                        "incoming" if _uid and _uid == _receiver_id else
                        "oversight")
    _st = str(getattr(obj, "status", "") or "")
    _cls = obj.__class__.__name__
    if _cls == "DirectSalePayment":
        _st = "completed"  # even for a legacy pending_md/confirmed row
    # (class, status) -> role that must act and sees Waiting.
    _actor_role = {
        ("OperationalExpense", "pending"): "md",
        ("WarehouseDelivery", "pending"): "gm",
        ("BranCollection", "pending_gm"): "gm",
        ("RecordCorrection", "pending"): "md",
        ("RoleChangeRequest", "pending_md_review"): "md",
        ("RoleChangeRequest", "pending_count"): "gm",
        ("RoleChangeRequest", "recount_requested"): "gm",
    }.get((_cls, _st))
    if _actor_role:
        _waiting = role == _actor_role and _uid != _sender_id
        out["viewer_status"] = "waiting" if _waiting else "pending"
        out["status_label"] = (
            "Waiting for MD" if _waiting and _cls == "DirectSalePayment"
            else "Waiting" if _waiting else "Pending")
        if _waiting:
            out["direction"] = "incoming"
    elif _st == "pending_md":
        out["viewer_status"] = "waiting" if role == "md" else "pending"
        out["status_label"] = "Waiting for MD" if role == "md" else "Pending"
    elif _st == "pending_gm":
        out["viewer_status"] = "waiting" if role == "gm" else "pending"
        out["status_label"] = "Waiting" if role == "gm" else "Pending"
    elif _st == "pending":
        out["viewer_status"] = ("waiting" if out["direction"] == "incoming"
                                else "pending")
        out["status_label"] = plain_label(out["viewer_status"])
    elif _st in ("returned", "rejected") and _cls in (
            "ProductionTransfer", "FinishedHandover", "SalesGoodsHandover",
            "MoneyHandover"):
        out["viewer_status"] = ("confirm_return"
                                if out["direction"] == "outgoing"
                                else "returned")
        out["status_label"] = plain_label(out["viewer_status"])
    elif _st == "partial":
        out["viewer_status"] = "partial"
        out["status_label"] = "Part received"
    elif _st:
        out["viewer_status"] = _st
        out["status_label"] = plain_label(_st)
    else:
        _fallback = (out.get("payment_status") or
                     getattr(obj, "payment_type", "") or
                     out.get("review_status") or "recorded")
        out["viewer_status"] = str(_fallback)
        out["status_label"] = plain_label(out["viewer_status"])
    if "review_note" in out:
        out["review_note"] = _plain_note(out["review_note"])
    # Records keep the actor who held the role when the record was
    # made, even after that person is reassigned or removed.
    try:
        from .role_management import person as _person, role_at_time, ROLE_TITLES
        _when = getattr(obj, "created_at", None)
        for _field in ("recorded_by_id", "sent_by_id", "sender_id",
                       "officer_id", "received_by_id", "issued_by_id",
                       "requested_by_id", "recipient_id", "receiver_id"):
            _uid2 = getattr(obj, _field, None)
            if _uid2:
                _p = _person(_uid2) or {}
                _r = role_at_time(_uid2, _when)
                _base = _field[:-3]
                out[f"{_base}_name"] = _p.get("full_name", "")
                out[f"{_base}_role"] = _r
                out[f"{_base}_role_title"] = ROLE_TITLES.get(_r)
        if _sender_id:
            _r = role_at_time(_sender_id, _when)
            out["actor"] = {**(_person(_sender_id) or {}),
                            "role": _r, "role_title": ROLE_TITLES.get(_r)}
    except Exception:
        pass
    out.setdefault("reference", getattr(obj, "reference", None) or getattr(obj, "reference_no", None) or f"{obj.__class__.__name__[:3].upper()}-{obj.pk}")
    out["locked"] = bool(getattr(obj, "is_locked", True))
    from .qr import payload_for_obj
    out["qr_payload"] = payload_for_obj(obj)
    # Nested JSON/dict field values get the same hiding rules as top level.
    cleaned = _clean(out, role)
    # Stage 4: the officer's own milling/packaging tier and cleaning
    # count difference are shown on their own record (not generic dicts).
    if obj.__class__.__name__ in ("MillingRecord", "PackagingRecord",
                                  "CleaningJob"):
        for _k in ("flag_level", "flagged_for_gm", "flagged_for_md",
                   "counts_differ", "returned_bags", "difference_bags"):
            if _k in out:
                cleaned[_k] = out[_k]
        if obj.__class__.__name__ == "CleaningJob":
            for _k in ("reference", "sent_bags", "quantity_sent",
                       "total_received", "shortfall_bags",
                       "over_received_bags", "returns"):
                if _k in out:
                    cleaned[_k] = out[_k]
    return _add_labels(cleaned)
