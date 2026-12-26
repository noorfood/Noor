"""Generic serialization. Hard rules: never emit password material, profit/
margin, or (to non-MD) landed cost; flag/loss fields only for md/gm
(brief 5.10, Phase 0 answer 3). Money/weights stay strings via Decimal str."""
import datetime, decimal, uuid
from django.db import models

ALWAYS_HIDE = {"password", "password_hash", "plain_password", "profit", "margin",
               "profit_margin", "gross_profit", "net_profit", "public_key", "pin_hash",
               "challenge_sha256", "expected_signature_sha256", "key_fingerprint", "csv_text",
               "push_token", "jti_hash", "refresh_token", "access_token",
               "signing_secret", "device_secret", "secret_key", "api_key"}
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

def serialize(obj, role=None, user=None):
    if obj is None: return None
    if isinstance(obj, dict): return _clean(obj, role)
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
        from .qr import payload_for_obj
        merged["qr_payload"] = payload_for_obj(obj)
        return _clean(merged, role)
    if obj.__class__.__name__ == "Notification":
        _pl = obj.payload or {}
        out["resource"] = _pl.get("resource", "")
        out["record_id"] = _pl.get("record_id")
        out["action"] = _pl.get("action", "")
    if "expected_company_amount" in out and "commission_amount" in out:
        out["gross_amount"] = out.get("total") or out.get("total_sale_value")
        out["commission_retained"] = out["commission_amount"]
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
        out["payment_status"] = "full" if obj.payment_type == "full" else "part"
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
                out["corrections"] = [{
                    "id": c.pk, "old_values": c.old_values,
                    "new_values": c.new_values,
                    "requested_by": c.requested_by_id,
                    "applied_by": c.applied_by_id,
                    "applied_at": c.applied_at.isoformat()
                    if c.applied_at else None,
                } for c in _applied]
        except Exception:
            pass
    # Stage 4 plain labels / flag fields (never "Pending Md").
    _LABELS = {"pending": "Pending", "waiting": "Waiting",
               "pending_md": "Waiting for MD", "pending_gm": "Waiting for GM",
               "received": "Part received", "in_progress": "In Progress",
               "needs_review": "Needs review", "returned_confirmed": "Return confirmed",
               "confirm_return": "Confirm return", "recorded": "Recorded",
               "normal": "Normal", "full": "Paid in full", "part": "Part paid",
               "partial": "Part received", "closed": "Closed"}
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
            "reason": getattr(r, "reason", "") or "",
            "received_by": r.received_by_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in _returns]
    if obj.__class__.__name__ in ("MillingRecord", "PackagingRecord"):
        _note = getattr(obj, "review_note", "") or ""
        _lvl = ("critical" if _note.startswith("[critical]")
                else "warning" if _note.startswith("[warning]")
                else "needs_review" if obj.review_status == "needs_review"
                else "ok")
        out["flag_level"] = _lvl
        out["flagged_for_gm"] = _lvl == "warning"
        out["flagged_for_md"] = _lvl == "critical"
        if obj.review_status == "pending":
            out["review_status"] = "normal"
    if obj.__class__.__name__ == "MoneyHandover":
        out["expected_basis"] = "cumulative_outstanding"
        out["expected_label"] = "Expected (all outstanding sales)"
        out["expected_note"] = ("Expected is all outstanding company money "
                                "from this sender, not only the last sale.")
    # Owner 2026-12-26: pending reads differently per viewer -- the
    # sender sees "Pending" (not yet accepted), the receiver sees
    # "Waiting" (waiting for their acknowledgement).
    _sender_id = next((getattr(obj, a, None) for a in
                       ("sent_by_id", "sender_id", "recorded_by_id")
                       if getattr(obj, a, None)), None)
    _receiver_id = next((getattr(obj, a, None) for a in
                         ("recipient_id", "receiver_id")
                         if getattr(obj, a, None)), None)
    if _sender_id or _receiver_id:
        _uid = getattr(user, "pk", user)
        out["direction"] = ("outgoing" if _uid and _uid == _sender_id else
                            "incoming" if _uid and _uid == _receiver_id else
                            "oversight")
        _st = getattr(obj, "status", "") or ""
        if _st == "pending_md":
            # GM recorded it: Pending. MD must confirm: Waiting for MD.
            out["viewer_status"] = "waiting" if role == "md" else "pending"
            out["status_label"] = "Waiting for MD" if role == "md" else "Pending"
        elif _st == "pending":
            out["viewer_status"] = ("waiting" if out["direction"] == "incoming"
                                    else "pending")
        elif _st in ("returned", "rejected"):
            out["viewer_status"] = ("confirm_return"
                                    if out["direction"] == "outgoing"
                                    else "returned")
        else:
            out["viewer_status"] = _st
        if "status_label" not in out:
            out["status_label"] = _LABELS.get(
                out["viewer_status"],
                out["viewer_status"].replace("_", " ").title())
    if not out.get("viewer_status"):
        _fallback = (getattr(obj, "status", "") or
                     out.get("payment_status") or
                     getattr(obj, "payment_type", "") or
                     out.get("review_status") or "recorded")
        out["viewer_status"] = str(_fallback)
        out["status_label"] = _LABELS.get(
            out["viewer_status"],
            out["viewer_status"].replace("_", " ").title())
        out.setdefault("direction", "outgoing" if _sender_id else "oversight")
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
    return cleaned
