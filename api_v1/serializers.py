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
MANAGER_ONLY = {"flag_level", "flag_reason", "loss_pct", "loss_kg", "loss_weight_kg",
                "expected_loss_pct", "normal_max_loss_pct", "warning_max_loss_pct",
                "max_loss_pct", "counts_differ"}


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

def serialize(obj, role=None):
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
    if "expected_company_amount" in out and "commission_amount" in out:
        out["gross_amount"] = out.get("total") or out.get("total_sale_value")
        out["commission_retained"] = out["commission_amount"]
    out.setdefault("reference", getattr(obj, "reference", None) or getattr(obj, "reference_no", None) or f"{obj.__class__.__name__[:3].upper()}-{obj.pk}")
    out["locked"] = bool(getattr(obj, "is_locked", True))
    from .qr import payload_for_obj
    out["qr_payload"] = payload_for_obj(obj)
    # Nested JSON/dict field values get the same hiding rules as top level.
    return _clean(out, role)
