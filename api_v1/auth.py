"""JWT (HS256, stdlib only) + device-bound rotating refresh tokens.

Design (brief 10.1): access 15 min, refresh 30 days rotating, bound to device
id, revoked on password change / suspension / logout. Signing key is
settings.SECRET_KEY (override with NOOR_API_JWT_SECRET). Tokens are standard
JWTs, so swapping in djangorestframework-simplejwt later keeps wire format.
User lookup prefers the repo's accounts.User; falls back to AUTH_USER_MODEL
(role from first group name, superuser = md) for standalone installs/tests.
Role is NEVER taken from the client."""
import base64, hashlib, hmac, json, secrets, time
from datetime import timedelta
from django.apps import apps
from django.conf import settings
from django.utils import timezone

ROLES = ["raw_store", "production", "finished_store", "sales_manager", "gm", "md"]
ACCESS_TTL = 15 * 60
REFRESH_TTL = 30 * 24 * 3600


def _b64(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
def _unb64(s): return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
def _secret(): return (getattr(settings, "NOOR_API_JWT_SECRET", "") or settings.SECRET_KEY).encode()


def encode_token(claims):
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    sig = _b64(hmac.new(_secret(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def decode_token(token):
    try:
        head, body, sig = token.split(".")
        expect = _b64(hmac.new(_secret(), f"{head}.{body}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expect):
            return None
        claims = json.loads(_unb64(body))
        if claims.get("exp", 0) < time.time():
            return None
        return claims
    except Exception:
        return None


def user_model():
    try:
        return apps.get_model("accounts", "User")
    except LookupError:
        from django.contrib.auth import get_user_model
        return get_user_model()


def roles_of(user):
    from .request_cache import memo as _memo
    return _memo(("roles_of", getattr(user,"pk",None)), lambda: _roles_of_impl(user))


def _roles_of_impl(user):
    """All roles user may act in: own permanent + covered role."""
    try:
        from .role_management import effective_roles
        if hasattr(user, "role"):
            return effective_roles(user)
    except Exception:
        pass
    r = role_of(user)
    return [r] if r else []


def role_of(user):
    from .request_cache import memo as _memo
    return _memo(("role_of", getattr(user,"pk",None)), lambda: _role_of_impl(user))


def _role_of_impl(user):
    # Permanent-role assignments / temporary cover win over the legacy
    # role field. A holder whose role is being covered cannot act in
    # that role; the cover acts in it under their own name and keeps
    # their own permanent role too (owner 2026-12-27).
    try:
        from .role_management import effective_role
        if hasattr(user, "role"):
            return effective_role(user)
    except Exception:
        pass
    role = getattr(user, "role", None)
    if role == "md": return "md"
    if role == "manager": return "gm"
    if role == "sales_manager": return "sales_manager"
    if role == "production_officer": return "production"
    if role == "store_officer":
        return "finished_store" if getattr(user, "store_type", "") == "finished" else "raw_store"
    if getattr(user, "is_superuser", False): return "md"
    try:
        g = user.groups.first()
        if g and g.name in ROLES: return g.name
    except Exception:
        pass
    return None


def user_status(user):
    st = getattr(user, "status", None)
    if st: return st
    return "active" if getattr(user, "is_active", True) else "suspended"


def public_user(user):
    roles = roles_of(user)
    own = None
    cover_role = None
    cover = None
    try:
        from .role_management import holder_role, cover_context
        own = holder_role(user)
        cover = cover_context(user)
        cover_role = cover["covering_role"] if cover else None
    except Exception:
        pass
    try:
        from .md_phone import md_phone_payload
        _md = md_phone_payload()
    except Exception:
        _md = {"md_phone": None, "md_name": "", "md_phone_set": False,
               "md_tel": None}
    return {"id": user.pk, "username": getattr(user, "username", ""),
            "full_name": getattr(user, "full_name", "") or getattr(user, "get_full_name", lambda: "")(),
            "phone": getattr(user, "phone", "") or "",
            # Call MD (2026-12-30f): every signed-in staff payload
            # carries the MD number the MD set in Control, or None
            # when he has not set it yet.
            "md_phone": _md["md_phone"], "md_name": _md["md_name"],
            "md_phone_set": _md["md_phone_set"], "md_tel": _md["md_tel"],
            "role": roles[0] if roles else None, "roles": roles,
            "permanent_role": own, "cover_role": cover_role,
            "cover": cover, "cover_context": cover,
            "is_covering": cover is not None,
            "status": user_status(user),
            "must_change_password": bool(getattr(user, "must_change_password", False)),
            "permissions": roles}


def find_user(username):
    return user_model().objects.filter(username=username).first()


def check_user_password(user, raw):
    if hasattr(user, "check_password"):
        try: return bool(user.check_password(raw))
        except Exception: return False
    return False


def role_version(user_id):
    """Version of role assignments affecting this user. Access tokens
    carry it; any counted change/cover/removal bumps it and old
    tokens stop working immediately."""
    try:
        from django.db.models import Q
        from .models import RoleAssignment
        rows = RoleAssignment.objects.filter(
            Q(user_id=user_id) | Q(covers_user_id=user_id)).filter(
            Q(request__isnull=False) | Q(is_cover=True)
            | Q(ended_at__isnull=False))
        latest = rows.order_by("-updated_at", "-id").first()
        if latest is None:
            return ""
        stamp = latest.ended_at or latest.updated_at or latest.started_at
        return f"{latest.pk}:{int(stamp.timestamp() * 1000000)}"
    except Exception:
        return ""


def issue_tokens(user, device_id=""):
    from .models import Device, RefreshTokenRecord
    now = int(time.time()); role = role_of(user)
    access = encode_token({"sub": str(user.pk), "role": role, "type": "access",
                           "device_id": device_id, "iat": now, "exp": now + ACCESS_TTL,
                           "rv": role_version(user.pk),
                           "jti": secrets.token_hex(16)})
    jti = secrets.token_hex(24)
    refresh = encode_token({"sub": str(user.pk), "role": role, "type": "refresh",
                            "device_id": device_id, "iat": now, "exp": now + REFRESH_TTL, "jti": jti})
    RefreshTokenRecord.objects.create(
        jti_hash=hashlib.sha256(jti.encode()).hexdigest(), user_id=user.pk,
        device_id=device_id, expires_at=timezone.now() + timedelta(seconds=REFRESH_TTL))
    device = None
    device_fresh = False
    if device_id:
        device, created = Device.objects.get_or_create(
            user_id=user.pk, device_id=device_id)
        # Re-login after logout: the device was deactivated but its push
        # token kept; reactivate it so catch-up push can reach it. (The
        # app still PATCHes devices/me with its current token after
        # login, which re-sends again for a changed token.)
        device_fresh = created or not device.is_active
        if not device.is_active:
            device.is_active = True
            device.save(update_fields=["is_active", "last_seen_at"])
    # Offline catch-up on login/refresh: re-send push for recent unread
    # attention rows (all of them to a fresh/reactivated device, else
    # only not-yet-sent, so refresh does not spam). Best-effort only;
    # the in-app list (?since=&unread=1) is the source of truth.
    catch_up = None
    unread = 0
    try:
        from .notifications import resend_unread_push, unread_count
        unread = unread_count(user.pk)
        if device is not None and device.push_token:
            catch_up = resend_unread_push(
                user.pk, device=device, include_sent=device_fresh)
            unread = catch_up["unread_count"]
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "catch-up push on login failed")
    user_out = public_user(user)
    user_out["notifications_unread"] = unread
    user_out["unread_count"] = unread
    return {"access": access, "refresh": refresh, "token_type": "Bearer",
            "access_expires_in": ACCESS_TTL, "user": user_out,
            "notifications_unread": unread, "unread_count": unread,
            "catch_up": catch_up}


def rotate_refresh(token, device_id=""):
    from .models import RefreshTokenRecord
    claims = decode_token(token or "")
    if not claims or claims.get("type") != "refresh":
        return None, "invalid_refresh"
    if device_id and claims.get("device_id") and claims["device_id"] != device_id:
        return None, "device_mismatch"
    rec = RefreshTokenRecord.objects.filter(
        jti_hash=hashlib.sha256(claims.get("jti", "").encode()).hexdigest()).first()
    if not rec or rec.revoked_at or rec.expires_at < timezone.now():
        return None, "revoked_refresh"
    user = user_model().objects.filter(pk=claims["sub"]).first()
    if not user or user_status(user) != "active" or not role_of(user):
        return None, "account_not_active"
    rec.revoked_at = timezone.now(); rec.save(update_fields=["revoked_at"])
    return issue_tokens(user, device_id or claims.get("device_id", "")), None


def revoke_all_refresh(user_id):
    from .models import RefreshTokenRecord
    RefreshTokenRecord.objects.filter(user_id=user_id, revoked_at__isnull=True).update(revoked_at=timezone.now())


def authenticate(request):
    """Return (user, role, error_code). Suspended/dismissed rejected everywhere."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None, None, "authentication_required"
    claims = decode_token(header[7:].strip())
    if not claims or claims.get("type") != "access":
        return None, None, "invalid_token"
    user = user_model().objects.filter(pk=claims.get("sub")).first()
    if not user:
        return None, None, "invalid_token"
    if user_status(user) != "active":
        return None, None, "account_suspended"
    if claims.get("rv", "") != role_version(user.pk):
        return None, None, "session_revoked"
    # Unassigned pool staff may sign in (e.g. waiting for cover/role)
    # but role gates block every operational endpoint.
    return user, role_of(user), None
