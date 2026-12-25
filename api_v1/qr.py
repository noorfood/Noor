"""Receipt QR payloads (owner 2026-12-25: QR must be real and scannable).

Canonical payload:  NOOR1|<subject>|<signature>
  subject   = "m:<app_label>.<Model>:<pk>" for bound records (exact model,
              so 3-letter reference prefixes can never collide), or
              "g:<reference>" for generic ApiRecord rows.
  signature = first 16 hex chars of HMAC-SHA256(SECRET_KEY,
              "noor-receipt-v1|<subject>") — 64 bits, server-verifiable,
              carries no amounts, names or secrets.

Short payload (~45 chars) keeps the QR at a low version with large modules,
which is what makes it scan perfectly on cheap phone cameras.
"""
import hashlib
import hmac

from django.conf import settings

PREFIX = "NOOR1"


def _sign(subject):
    mac = hmac.new(str(settings.SECRET_KEY).encode(),
                   f"noor-receipt-v1|{subject}".encode(), hashlib.sha256)
    return mac.hexdigest()[:16].upper()


def payload_for_obj(obj):
    if obj is None or getattr(obj, "pk", None) is None:
        return None
    if obj.__class__.__name__ == "ApiRecord":
        ref = getattr(obj, "reference", None)
        if not ref:
            return None
        subject = f"g:{ref}"
    else:
        subject = f"m:{obj._meta.app_label}.{obj.__class__.__name__}:{obj.pk}"
    return f"{PREFIX}|{subject}|{_sign(subject)}"


def parse_payload(code):
    """Return subject if code is a genuine Noor QR payload, else None.

    Returns the string "invalid" when it looks like a Noor payload but the
    signature does not check out (tampered / forged), so callers can say so
    plainly instead of a generic not-found.
    """
    text = str(code or "").strip()
    if not text.upper().startswith(PREFIX + "|"):
        return None
    parts = text.split("|")
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return "invalid"
    subject, sig = parts[1], parts[2].strip().upper()
    if not hmac.compare_digest(sig, _sign(subject)):
        return "invalid"
    return subject
