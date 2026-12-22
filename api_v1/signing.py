"""Device-bound signing (challenge-response) + PIN lockout for api_v1.

No new tables / migration: state lives in existing ApiRecord rows
(kind='sign_challenge' / 'pin_state' / 'signing_event') and the existing
Device.public_key field. Coordinator wires these into views/registry; this
module only raises SigningError(status, code, message) on refusal.

Device key model (Phase 0 answer 4.5, interim):
  The native app generates a random device secret (>=32 bytes), keeps it in
  the platform keystore, and registers its hex form once (authenticated;
  coordinator should also gate registration/rotation behind password or PIN
  re-entry). Despite the historical field name, Device.public_key therefore
  holds a *shared HMAC secret*, not a public key: a database leak would
  compromise signing for registered devices, so treat that column as secret
  material (never serialize it back to clients).
  Signature = HMAC-SHA256(key_bytes, challenge.encode()).hexdigest()
  ECDSA upgrade path: generate a keypair on-device (private key never leaves
  the keystore), register the true public key in the same field, and verify
  an ECDSA signature over the challenge instead of the HMAC below. The
  challenge issue/expiry/one-time/event logic here carries over unchanged;
  only register_device_key validation and the signature check change.

Challenge at rest: the challenge string is returned exactly once from
issue_challenge and is never stored. The row stores sha256(challenge) plus
sha256(expected_signature) computed at issue time from the then-registered
device key, so verification constant-time-compares sha256(presented
signature) without needing the plaintext challenge. Consequence: a
challenge can only be issued for a device with a registered key, and
rotating the key after issue invalidates outstanding challenges (the stored
key fingerprint no longer matches) -- the client simply requests a fresh
challenge. Failed signature attempts do not consume a challenge (HMAC
brute force is infeasible inside the 5-minute window); a successful verify
consumes it atomically, so replay is refused.

PIN: 4 digits, stored only as a Django password hash in one
kind='pin_state' ApiRecord per user. 5 consecutive wrong attempts lock PIN
signing for 15 minutes; even the correct PIN is refused while locked.
Success resets the counter. Only the MD role may reset (clear) a PIN.
Setting a PIN clears any lock, so the coordinator must gate set_pin behind
password re-entry (verify_password_reentry) or MD action.

Every function takes an optional `now` (aware/naive datetime or epoch
seconds) so tests can inject time; production callers omit it.
"""
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone

from .models import ApiRecord, Device

CHALLENGE_TTL = timedelta(minutes=5)
PIN_MAX_ATTEMPTS = 5
PIN_LOCKOUT = timedelta(minutes=15)
MIN_KEY_BYTES = 32
SIGN_METHODS = {"fingerprint", "pin", "password", "biometric"}

# Repeated digits, straight runs, and the common keypad column.
WEAK_PINS = (
    {str(d) * 4 for d in range(10)}
    | {"0123", "1234", "2345", "3456", "4567", "5678", "6789",
       "9876", "8765", "7654", "6543", "5432", "4321", "3210",
       "2580", "0852", "1212", "2121", "1010", "0101"}
)


class SigningError(Exception):
    """Refusal carrying the HTTP status/code the coordinator should return."""

    def __init__(self, status, code, message, fields=None):
        super().__init__(message)
        self.status = status
        self.status_code = status
        self.code = code
        self.message = message
        self.fields = fields or {}


def _now(now=None):
    if now is None:
        return timezone.now()
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, tz=dt_timezone.utc)
    if now.tzinfo is None:  # treat naive injected times as UTC
        return now.replace(tzinfo=dt_timezone.utc)
    return now


def _parse_time(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return _now(value)
    return _now(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _sha256_hex(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _device_key_bytes(user_id, device_id):
    """Registered HMAC secret for (user, device), or None if absent/invalid."""
    device = Device.objects.filter(user_id=user_id, device_id=str(device_id)).first()
    if not device or not device.public_key:
        return None
    try:
        key = bytes.fromhex(device.public_key.strip())
    except (ValueError, AttributeError):
        return None
    return key if len(key) >= MIN_KEY_BYTES else None


# ---- device key registration -------------------------------------------------

def register_device_key(user_id, device_id, key_hex):
    """Register/rotate the device HMAC secret (hex, >=32 bytes) on Device.

    Returns a small dict; the key itself is never echoed back. Rotating the
    key invalidates any outstanding challenges for the device.
    """
    if not device_id:
        raise SigningError(422, "invalid_device", "device_id is required.",
                           {"device_id": ["Required."]})
    if not isinstance(key_hex, str):
        raise SigningError(422, "invalid_device_key", "Device key must be hex.",
                           {"key": ["Must be a hex string."]})
    normalized = key_hex.strip().lower()
    try:
        key = bytes.fromhex(normalized)
    except ValueError:
        raise SigningError(422, "invalid_device_key", "Device key must be hex.",
                           {"key": ["Must be a hex string."]})
    if len(key) < MIN_KEY_BYTES:
        raise SigningError(422, "weak_device_key",
                           f"Device key needs at least {MIN_KEY_BYTES} bytes.",
                           {"key": [f"At least {MIN_KEY_BYTES * 2} hex characters."]})
    device, _ = Device.objects.update_or_create(
        user_id=user_id, device_id=str(device_id),
        defaults={"public_key": normalized})
    return {"user_id": user_id, "device_id": device.device_id, "registered": True}


# ---- challenge-response signing ----------------------------------------------

def issue_challenge(user_id, device_id, now=None):
    """Issue a one-time, 5-minute challenge for a registered device.

    Returns {challenge_id, challenge (hex, shown once), expires_at (ISO 8601)}.
    """
    now = _now(now)
    if not device_id:
        raise SigningError(422, "invalid_device", "device_id is required.",
                           {"device_id": ["Required."]})
    key = _device_key_bytes(user_id, device_id)
    if key is None:
        raise SigningError(422, "device_key_not_registered",
                           "This device has no signing key. Register the device key first.")
    challenge = secrets.token_hex(32)
    challenge_id = uuid.uuid4().hex
    expires_at = now + CHALLENGE_TTL
    expected_signature = hmac.new(key, challenge.encode(), hashlib.sha256).hexdigest()
    ApiRecord.objects.create(
        kind="sign_challenge", reference=challenge_id, status="pending",
        owner_id=user_id,
        payload={
            "user_id": user_id,
            "device_id": str(device_id),
            "challenge_sha256": _sha256_hex(challenge),
            "expected_signature_sha256": _sha256_hex(expected_signature),
            "key_fingerprint": hashlib.sha256(key).hexdigest(),
            "issued_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "used": False,
            "used_at": None,
        })
    return {"challenge_id": challenge_id, "challenge": challenge,
            "expires_at": expires_at.isoformat()}


def verify_signature(user_id, device_id, challenge_id, signature_hex, method,
                     now=None):
    """Verify HMAC-SHA256(device_key, challenge) for an issued challenge.

    On success consumes the challenge (one-time), records a
    kind='signing_event' ApiRecord, and returns a small dict. Refusals:
    404 unknown challenge, 403 wrong user/device or bad signature,
    409 replay, 422 expired / malformed signature / unknown method.
    """
    now = _now(now)
    method = str(method or "").strip().lower()
    if method not in SIGN_METHODS:
        raise SigningError(422, "bad_signature_method", "Unknown signature method.",
                           {"method": ["Use fingerprint, pin or password."]})
    record = ApiRecord.objects.filter(
        kind="sign_challenge", reference=str(challenge_id or "")).first()
    if record is None:
        raise SigningError(404, "challenge_not_found", "Signing challenge not found.")
    payload = record.payload or {}
    if payload.get("user_id") != user_id or payload.get("device_id") != str(device_id):
        raise SigningError(403, "challenge_device_mismatch",
                           "This challenge was issued for a different user or device.")
    if payload.get("used") or record.status == "used":
        raise SigningError(409, "challenge_replayed",
                           "This challenge was already used. Request a new one.")
    if now >= _parse_time(payload.get("expires_at")):
        raise SigningError(422, "challenge_expired",
                           "This challenge has expired. Request a new one.")
    key = _device_key_bytes(user_id, device_id)
    if key is None or not hmac.compare_digest(
            hashlib.sha256(key).hexdigest(), payload.get("key_fingerprint", "")):
        raise SigningError(403, "device_key_changed",
                           "The device signing key changed. Request a new challenge.")
    if not isinstance(signature_hex, str):
        raise SigningError(422, "invalid_signature", "Signature must be hex.")
    try:
        presented = bytes.fromhex(signature_hex.strip()).hex()
    except ValueError:
        raise SigningError(422, "invalid_signature", "Signature must be hex.")
    if not hmac.compare_digest(_sha256_hex(presented),
                               payload.get("expected_signature_sha256", "")):
        raise SigningError(403, "invalid_signature", "Signature does not match.")

    # Atomically claim the challenge so a concurrent replay cannot also pass.
    with transaction.atomic():
        claimed = ApiRecord.objects.filter(pk=record.pk, status="pending").update(
            status="used")
        if claimed != 1:
            raise SigningError(409, "challenge_replayed",
                               "This challenge was already used. Request a new one.")
        record.refresh_from_db()
        payload = dict(record.payload or {})
        payload["used"] = True
        payload["used_at"] = now.isoformat()
        record.payload = payload
        record.save(update_fields=["payload", "updated_at"])
        ApiRecord.objects.create(
            kind="signing_event", reference=str(challenge_id), status="recorded",
            owner_id=user_id,
            payload={"method": method, "device_id": str(device_id),
                     "time": now.isoformat(), "challenge_id": str(challenge_id),
                     "user_id": user_id})
    return {"verified": True, "method": method, "device_id": str(device_id),
            "challenge_id": str(challenge_id), "signed_at": now.isoformat()}


# ---- PIN ---------------------------------------------------------------------

def _pin_record(user_id, create=False):
    qs = ApiRecord.objects.filter(kind="pin_state", owner_id=user_id)
    record = qs.first()
    if record is None and create:
        record = ApiRecord.objects.create(
            kind="pin_state", reference=str(user_id), status="recorded",
            owner_id=user_id, payload={})
    return record


def _save_pin_state(record, payload, now):
    payload["updated_at"] = now.isoformat()
    record.payload = payload
    record.save(update_fields=["payload", "updated_at"])


def set_pin(user_id, pin, now=None):
    """Set/replace a user's 4-digit PIN (hashed at rest, clears any lock).

    Coordinator must gate this behind password re-entry or MD action.
    """
    now = _now(now)
    if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
        raise SigningError(422, "invalid_pin", "PIN must be exactly 4 digits.",
                           {"pin": ["Exactly 4 digits."]})
    if pin in WEAK_PINS:
        raise SigningError(422, "weak_pin", "That PIN is too easy to guess.",
                           {"pin": ["Choose a less obvious PIN."]})
    with transaction.atomic():
        record = _pin_record(user_id, create=True)
        payload = dict(record.payload or {})
        payload.update({"pin_hash": make_password(pin), "failed_attempts": 0,
                        "locked_until": None})
        _save_pin_state(record, payload, now)
    return {"pin_set": True}


def verify_pin(user_id, pin, now=None):
    """True if the PIN matches; raises SigningError otherwise.

    5 consecutive wrong attempts lock PIN signing for 15 minutes
    (423 pin_locked); the correct PIN is still refused while locked.
    A success -- or the lock expiring -- resets the attempt counter.
    """
    now = _now(now)
    # Decide the outcome inside the transaction, but raise only after it
    # commits -- raising inside atomic() would roll back the attempt counter.
    error = None
    with transaction.atomic():
        record = (ApiRecord.objects.select_for_update()
                  .filter(kind="pin_state", owner_id=user_id).first())
        payload = dict(record.payload or {}) if record else {}
        if record is None or not payload.get("pin_hash"):
            error = SigningError(422, "pin_not_set", "No PIN is set for this user.")
        else:
            locked_until = _parse_time(payload.get("locked_until"))
            if locked_until is not None and now < locked_until:
                error = SigningError(
                    423, "pin_locked",
                    "PIN signing is locked after too many wrong attempts. "
                    "Try again later or ask the MD to reset it.",
                    {"locked_until": [locked_until.isoformat()]})
            else:
                if locked_until is not None:  # lock has expired: fresh attempts
                    payload["failed_attempts"] = 0
                    payload["locked_until"] = None
                if isinstance(pin, str) and check_password(pin, payload["pin_hash"]):
                    payload["failed_attempts"] = 0
                    payload["locked_until"] = None
                    _save_pin_state(record, payload, now)
                    return True
                attempts = int(payload.get("failed_attempts") or 0) + 1
                payload["failed_attempts"] = attempts
                if attempts >= PIN_MAX_ATTEMPTS:
                    locked_until = now + PIN_LOCKOUT
                    payload["locked_until"] = locked_until.isoformat()
                    _save_pin_state(record, payload, now)
                    error = SigningError(
                        423, "pin_locked",
                        "PIN signing is locked after too many wrong attempts. "
                        "Try again later or ask the MD to reset it.",
                        {"locked_until": [locked_until.isoformat()]})
                else:
                    _save_pin_state(record, payload, now)
                    error = SigningError(
                        422, "invalid_pin", "PIN is wrong.",
                        {"attempts_remaining": [PIN_MAX_ATTEMPTS - attempts]})
    raise error


def reset_pin(actor_role, user_id, now=None):
    """MD-only: clear a user's PIN and any lockout. Idempotent."""
    now = _now(now)
    if actor_role != "md":
        raise SigningError(403, "forbidden_role", "Only the MD can reset a PIN.")
    with transaction.atomic():
        record = _pin_record(user_id)
        if record is not None:
            payload = dict(record.payload or {})
            payload.update({"pin_hash": None, "failed_attempts": 0,
                            "locked_until": None})
            _save_pin_state(record, payload, now)
    return {"pin_reset": True}


# ---- password re-entry --------------------------------------------------------

def verify_password_reentry(user, password):
    """True if `password` matches the user's account password, else raise."""
    from . import auth as A  # local import: keeps module import order simple
    if user is None or not password or not A.check_user_password(user, password):
        raise SigningError(422, "invalid_password", "Password is wrong.",
                           {"password": ["Wrong."]})
    return True
