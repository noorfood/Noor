"""Offline sync replay, push abstraction, and private attachment storage.

Coordinator integration notes (this module deliberately edits no views/models):

* Sync: the ``POST /api/v1/sync/`` handler should authenticate the user, then
  call :func:`replay_sync_batch` with a ``dispatch_fn`` closure that performs
  the real internal dispatch for one queued write as that user/role, e.g.
  ``lambda method, path, body, key: internal_dispatch(user, role, method,
  path, body, idempotency_key=key)`` returning ``(status_code, response_dict)``.
  The closure must enforce the same role/permission checks as a live request;
  this module does not authorise anything itself (``role`` is accepted for
  signature symmetry/logging and is not trusted as an authorisation check).
* Push: :func:`send_push` always writes a ``Notification`` row first, so the
  existing ``GET /api/v1/notifications/`` polling endpoint is the fallback
  whether or not FCM is configured. Push is best-effort on top of that.
* Attachments: validate with :func:`validate_attachment`, store bytes via
  :func:`get_storage`, and persist only the returned ``storage_key`` (plus
  filename/content_type/size) on the ``Attachment`` row. Never persist or
  return a public URL; hand out :meth:`AttachmentStorage.signed_url` results
  only to an authorised owner, for a short expiry.

Honesty limits: no real FCM/Cloudinary credentials exist in this repo and
nothing here fakes a successful external call. Unconfigured push/storage
raise/report ``not_configured`` instead of pretending. FCM HTTP v1 auth is
service-account OAuth2 (``FCM_SERVICE_ACCOUNT_FILE`` + ``FCM_PROJECT_ID``,
see :class:`FcmPushTransport`); the legacy ``FCM_SERVER_KEY`` bearer path is
kept only as a documented fallback and will be rejected by real FCM. The
Cloudinary private-download signature format should still be checked against
current Cloudinary docs with a throwaway account before live use.
"""
import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Protocol, runtime_checkable

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils.module_loading import import_string

from .models import Device, IdempotencyRecord, Notification

__all__ = [
    "replay_sync_batch",
    "PushTransport", "FakePushTransport", "FcmPushTransport",
    "PushNotConfigured", "PushDeliveryError", "send_push",
    "resolve_push_transport",
    "AttachmentStorage", "LocalFakeStorage", "CloudinaryStorage",
    "StorageNotConfigured", "StorageError", "AttachmentValidationError",
    "validate_attachment", "get_storage", "MAX_ATTACHMENT_BYTES",
]


# --------------------------------------------------------------------------
# 1. Offline sync replay
# --------------------------------------------------------------------------

_SYNC_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _user_id_of(user):
    """Accept a user object (``.pk``) or a plain integer id (models use ints)."""
    uid = getattr(user, "pk", user)
    if isinstance(uid, bool) or not isinstance(uid, int):
        raise ValueError("user must be a user object with an integer pk or an int id")
    return uid


def _body_hash(body):
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def _jsonable(value):
    """Round-trip through JSON so stored/returned responses are JSON-safe."""
    return json.loads(json.dumps(value, default=str))


def _sync_error(client_id, status_code, code, message, fields=None):
    return {"client_id": client_id, "status": "error", "status_code": status_code,
            "response": {"code": code, "message": message, "fields": fields or {}}}


def _validate_sync_item(item):
    """Return (client_id, key, method, path, body, fields). fields=={} if valid."""
    if not isinstance(item, dict):
        return None, None, None, None, None, {"item": ["Each sync item must be an object."]}
    fields = {}
    client_id = item.get("client_id")
    if client_id is None or (isinstance(client_id, str) and not client_id.strip()):
        fields["client_id"] = ["Required."]
    key = item.get("idempotency_key")
    if not isinstance(key, str) or not key.strip():
        fields["idempotency_key"] = ["Required non-empty string."]
    elif len(key) > 200:
        fields["idempotency_key"] = ["Maximum 200 characters."]
    method = item.get("method")
    if not isinstance(method, str) or method.upper() not in _SYNC_METHODS:
        fields["method"] = ["Use POST, PUT, PATCH or DELETE for queued writes."]
    else:
        method = method.upper()
    path = item.get("endpoint") or item.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        fields["endpoint"] = ["Required path starting with '/'."]
    elif len(path) > 300:
        fields["endpoint"] = ["Maximum 300 characters."]
    body = item.get("body", {})
    if body is None:
        body = {}
    if not isinstance(body, dict):
        fields["body"] = ["Must be an object."]
    return client_id, key, method, path, body, fields


def replay_sync_batch(user, role, items, dispatch_fn):
    """Replay one offline-queued batch, item by item, in order.

    ``items``: ``[{client_id, idempotency_key, method, endpoint|path, body}]``
    ``dispatch_fn(method, path, body, idempotency_key) -> (status_code, dict)``
    is supplied by the coordinator and performs the real internal dispatch.

    Returns a list, one result per item, in input order::

        {client_id, status: accepted|duplicate|conflict|error,
         status_code, response}

    Rules:
    * An existing ``IdempotencyRecord`` for this user + key short-circuits to
      ``duplicate`` with the stored status_code/response; dispatch is NOT
      called again (this is what makes client retries safe).
    * ``409`` from dispatch -> ``conflict``: surfaced to the client for human
      resolution, never silently retried or swallowed as accepted.
    * ``>=500`` or a dispatch exception -> ``error`` (retryable later).
    * Other 4xx -> ``error`` with the real status_code (permanent; client
      should drop/fix the queued item).
    * Malformed items -> ``error`` 422 with field messages.
    * One bad item never aborts the batch.

    Recording policy: only successful outcomes are recorded. Errors and
    conflicts are NOT recorded, so a later retry (or keep-mine
    resolution) re-dispatches instead of replaying a stored failure
    forever -- the queued-decision hang in owner screenshots.
    """
    if not isinstance(items, (list, tuple)):
        raise ValueError("items must be a list of sync item objects")
    if not callable(dispatch_fn):
        raise ValueError("dispatch_fn must be callable")
    user_id = _user_id_of(user)
    results = []
    for item in items:
        client_id, key, method, path, body, fields = _validate_sync_item(item)
        if fields:
            results.append(_sync_error(client_id, 422, "invalid_sync_item",
                                       "Sync item is not valid.", fields))
            continue
        try:
            prev = IdempotencyRecord.objects.filter(user_id=user_id, key=key).first()
        except Exception:
            prev = None
        if prev is not None and prev.status_code >= 400:
            # Stored failure from an older build: never poison retries.
            try:
                prev.delete()
            except Exception:
                pass
            prev = None
        if prev is not None:
            _hashes = {_body_hash(body),
                       hashlib.sha256(json.dumps(body, default=str).encode()).hexdigest()}
            _keep = bool(body.get("keep_mine") or body.get("force_resolution")
                         or str(body.get("resolution") or "").lower()
                         in ("keep_mine", "keep-mine", "mine"))
            if (prev.method != method or prev.path != path
                    or (prev.body_hash not in _hashes and not _keep)):
                results.append(_sync_error(
                    client_id, 409, "idempotency_conflict",
                    "Idempotency-Key was used with a different request."))
                continue
            if prev is not None:
                results.append({"client_id": client_id, "status": "duplicate",
                                "status_code": prev.status_code,
                                "response": prev.response or {}})
                continue
        try:
            outcome = dispatch_fn(method, path, body, key)
            status_code, response = outcome
            if isinstance(status_code, bool) or not isinstance(status_code, int):
                raise TypeError("dispatch_fn must return (int status_code, dict)")
            if not isinstance(response, dict):
                response = {"data": response}
            response = _jsonable(response)
        except Exception:
            # Generic message: do not leak internal exception text to clients.
            results.append(_sync_error(client_id, 500, "dispatch_failed",
                                       "This item could not be applied. Retry later."))
            continue
        if status_code == 409:
            status = "conflict"
        elif 200 <= status_code < 300:
            status = "accepted"
        else:
            status = "error"
        if 200 <= status_code < 300:
            try:
                # savepoint: the real dispatcher may already have recorded
                # this key (views.dispatch does), which must not poison us.
                with transaction.atomic():
                    IdempotencyRecord.objects.create(
                        user_id=user_id, key=key, method=method, path=path,
                        body_hash=_body_hash(body), status_code=status_code,
                        response=response)
            except IntegrityError:
                pass  # already recorded by dispatch_fn; replay stays duplicate-safe
        results.append({"client_id": client_id, "status": status,
                        "status_code": status_code, "response": response})
    return results


# --------------------------------------------------------------------------
# 2. Push notifications (Notification row + polling is the source of truth)
# --------------------------------------------------------------------------

class PushNotConfigured(Exception):
    """FCM env credentials are missing; push cannot be attempted."""


class PushDeliveryError(Exception):
    """A configured push transport failed to deliver."""


@runtime_checkable
class PushTransport(Protocol):
    """Anything with ``send(token, title, body, data) -> dict``.

    Implementations raise :class:`PushNotConfigured` when unconfigured and
    :class:`PushDeliveryError` (or any exception) on delivery failure; they
    must never return a fake success.
    """

    def send(self, token, title, body, data=None):  # pragma: no cover - protocol
        ...


class FakePushTransport:
    """In-memory transport for tests/dev. Records every send in ``.sent``."""

    def __init__(self, fail_with=None):
        self.sent = []
        self.fail_with = fail_with

    def send(self, token, title, body, data=None):
        if self.fail_with is not None:
            raise self.fail_with
        record = {"token": token, "title": title, "body": body,
                  "data": dict(data or {})}
        self.sent.append(record)
        return {"ok": True, "message_id": f"fake-{len(self.sent)}"}


def _fcm_env():
    return os.environ.get("FCM_SERVER_KEY", "").strip(), \
        os.environ.get("FCM_PROJECT_ID", "").strip()


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


# Module-level OAuth2 access-token cache, keyed by (client_email, token_uri),
# so a fresh transport per notification does not re-mint every time. Values
# are (access_token, expires_at_epoch). Tokens only; never the private key.
_FCM_TOKEN_CACHE = {}
_FCM_TOKEN_LOCK = threading.Lock()
_FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_FCM_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"


class FcmPushTransport:
    """Firebase Cloud Messaging HTTP v1 transport (stdlib urllib only).

    Preferred auth -- service account OAuth2: set ``FCM_SERVICE_ACCOUNT_FILE``
    to the path of a Firebase service-account JSON key file (env only; the
    file itself must never be committed) and ``FCM_PROJECT_ID`` (or rely on
    ``project_id`` inside the file). A short-lived OAuth2 access token is
    minted by signing an RS256 JWT with the service-account private key
    (``cryptography`` imported lazily) and exchanging it at the token
    endpoint; the token is cached until shortly before expiry. A missing /
    unreadable / incomplete key file, a missing project id, or a missing
    ``cryptography`` install raises :class:`PushNotConfigured` at
    construction -- never fake success.

    Legacy fallback -- ``FCM_SERVER_KEY`` + ``FCM_PROJECT_ID``: kept only so
    old deployments keep their previous behaviour (the key is sent as the
    bearer credential). WARNING: real FCM HTTP v1 does NOT accept a legacy
    server key as a bearer token, so sends on this path will honestly fail
    with :class:`PushDeliveryError`; configure the service account instead.
    When both are set the service account wins.

    Explicit constructor args override the environment (for tests). ``opener``
    is used for the FCM send; ``token_opener`` (default: ``opener``) for the
    OAuth2 token exchange.
    """

    def __init__(self, server_key=None, project_id=None, opener=None,
                 timeout=10, service_account_file=None, token_opener=None):
        env_key, env_project = _fcm_env()
        self.server_key = (server_key if server_key is not None else env_key) or ""
        self.project_id = (project_id if project_id is not None
                           else env_project) or ""
        if service_account_file is None and server_key is None:
            # Explicit legacy args (tests) must not be hijacked by env SA.
            service_account_file = os.environ.get(
                "FCM_SERVICE_ACCOUNT_FILE", "").strip()
        self.service_account_file = service_account_file or ""
        self.opener = opener or urllib.request.urlopen
        self.token_opener = token_opener or self.opener
        self.timeout = timeout
        self._service_account = None
        if self.service_account_file:
            self._service_account = self._load_service_account(
                self.service_account_file)
            if not self.project_id:
                self.project_id = str(
                    self._service_account.get("project_id") or "").strip()
            if not self.project_id:
                raise PushNotConfigured(
                    "FCM is not configured: set FCM_PROJECT_ID (the "
                    "service-account file has no project_id).")
            self._require_cryptography()
        elif not self.server_key or not self.project_id:
            raise PushNotConfigured(
                "FCM is not configured: set FCM_SERVICE_ACCOUNT_FILE and "
                "FCM_PROJECT_ID (preferred), or legacy FCM_SERVER_KEY and "
                "FCM_PROJECT_ID.")

    @staticmethod
    def _load_service_account(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise PushNotConfigured(
                "FCM is not configured: FCM_SERVICE_ACCOUNT_FILE could not "
                "be read as JSON.") from exc
        if not isinstance(data, dict) or not data.get("client_email") \
                or not data.get("private_key"):
            raise PushNotConfigured(
                "FCM is not configured: the service-account file lacks "
                "client_email/private_key.")
        return data

    @staticmethod
    def _require_cryptography():
        try:
            import cryptography  # noqa: F401
        except ImportError as exc:
            raise PushNotConfigured(
                "FCM is not configured: the 'cryptography' package is "
                "required to sign service-account JWTs.") from exc

    @property
    def auth_mode(self):
        return "service_account" if self._service_account else "legacy_server_key"

    def __repr__(self):  # never leak key material
        return (f"FcmPushTransport(project_id={self.project_id!r}, "
                f"auth={self.auth_mode!r})")

    # -- OAuth2 service-account token minting ------------------------------

    def _mint_jwt(self):
        """RS256 JWT for the OAuth2 jwt-bearer grant (signed lazily)."""
        self._require_cryptography()
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        account = self._service_account
        token_uri = account.get("token_uri") or _FCM_DEFAULT_TOKEN_URI
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT"}
        if account.get("private_key_id"):
            header["kid"] = account["private_key_id"]
        claims = {"iss": account["client_email"], "scope": _FCM_SCOPE,
                  "aud": token_uri, "iat": now, "exp": now + 3600}
        signing_input = ".".join([
            _b64url(json.dumps(header, separators=(",", ":")).encode()),
            _b64url(json.dumps(claims, separators=(",", ":")).encode()),
        ]).encode("ascii")
        try:
            private_key = serialization.load_pem_private_key(
                str(account["private_key"]).encode(), password=None)
            signature = private_key.sign(
                signing_input, padding.PKCS1v15(), hashes.SHA256())
        except Exception as exc:
            raise PushNotConfigured(
                "FCM is not configured: the service-account private_key "
                "could not be used for RS256 signing.") from exc
        return signing_input.decode("ascii") + "." + _b64url(signature)

    def _access_token(self):
        account = self._service_account
        token_uri = account.get("token_uri") or _FCM_DEFAULT_TOKEN_URI
        cache_key = (account["client_email"], token_uri)
        with _FCM_TOKEN_LOCK:
            cached = _FCM_TOKEN_CACHE.get(cache_key)
            if cached and cached[1] > time.time() + 60:
                return cached[0]
            form = urllib.parse.urlencode({
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": self._mint_jwt(),
            }).encode()
            request = urllib.request.Request(
                token_uri, data=form, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with self.token_opener(request, timeout=self.timeout) as resp:
                    raw = resp.read() or b"{}"
                    status = getattr(resp, "status", 200)
            except urllib.error.HTTPError as exc:
                raise PushDeliveryError(
                    f"FCM OAuth2 token exchange was rejected "
                    f"(HTTP {exc.code}).") from exc
            except (urllib.error.URLError, OSError) as exc:
                raise PushDeliveryError(
                    "FCM OAuth2 token endpoint could not be reached.") from exc
            if status >= 300:
                raise PushDeliveryError(
                    f"FCM OAuth2 token exchange was rejected (HTTP {status}).")
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = {}
            token = parsed.get("access_token") or ""
            if not token:
                raise PushDeliveryError(
                    "FCM OAuth2 token exchange returned no access token.")
            try:
                expires_in = int(parsed.get("expires_in") or 3600)
            except (TypeError, ValueError):
                expires_in = 3600
            _FCM_TOKEN_CACHE[cache_key] = (token, time.time() + expires_in)
            return token

    def _bearer(self):
        if self._service_account:
            return self._access_token()
        return self.server_key  # legacy fallback; see class docstring

    # -- Send ---------------------------------------------------------------

    # Android notification channel created by the app
    # (NoorMessagingService.CHANNEL_ID, IMPORTANCE_HIGH). The channel_id
    # MUST match: without it, background notification messages are shown
    # by the system on FCM's fallback channel (default importance), so
    # they land silently in the tray instead of popping up heads-up.
    ANDROID_CHANNEL_ID = "noor"

    def _build_request(self, token, title, body, data=None, bearer=None):
        # FCM data values must be strings.
        str_data = {str(k): str(v) for k, v in (data or {}).items()}
        # notification+data (not data-only): background/killed apps get a
        # system-displayed heads-up; foreground apps get onMessageReceived
        # with the same generic title/body. HIGH priority + the app's
        # high-importance channel is what makes it pop up. Text stays
        # generic (matrix title/body only, no amounts/names).
        android_notification = {
            "channel_id": self.ANDROID_CHANNEL_ID,
            "sound": "default",
            "default_vibrate_timings": True,
            "notification_priority": "PRIORITY_HIGH",
            "visibility": "PUBLIC",
        }
        tag = str_data.get("notification_id") or str_data.get("reference")
        if tag:
            # Same notification re-sent replaces, never stacks duplicates.
            android_notification["tag"] = tag[:64]
        payload = {"message": {
            "token": token,
            "notification": {"title": title, "body": body},
            "data": str_data,
            "android": {"priority": "HIGH",
                        "notification": android_notification},
        }}
        url = (f"https://fcm.googleapis.com/v1/projects/"
               f"{urllib.parse.quote(self.project_id)}/messages:send")
        return urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {bearer or self._bearer()}",
                     "Content-Type": "application/json"})

    def send(self, token, title, body, data=None):
        request = self._build_request(token, title, body, data)
        try:
            with self.opener(request, timeout=self.timeout) as resp:
                raw = resp.read() or b"{}"
                status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:500]
            except Exception:
                pass
            err_obj = PushDeliveryError(
                f"FCM rejected the message (HTTP {exc.code}).")
            # Dead token: app uninstalled / token rotated. Caller
            # deactivates the device so it is never pushed again.
            err_obj.dead_token = exc.code in (400, 404) and any(
                marker in detail for marker in
                ("UNREGISTERED", "INVALID_ARGUMENT", "NotRegistered",
                 "InvalidRegistration"))
            raise err_obj from exc
        except (urllib.error.URLError, OSError) as exc:
            raise PushDeliveryError("FCM could not be reached.") from exc
        if status >= 300:
            raise PushDeliveryError(f"FCM rejected the message (HTTP {status}).")
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = {}
        return {"ok": True, "message_id": parsed.get("name", "")}


class _CallableTransport:
    """Adapt a plain ``callable(token, title, body, data)`` to ``.send``."""

    def __init__(self, fn):
        self._fn = fn

    def send(self, token, title, body, data=None):
        return self._fn(token, title, body, data)


def resolve_push_transport(transport=None):
    """Return a transport object with ``.send(token, title, body, data)``.

    Resolution order: explicit ``transport`` argument, then
    ``settings.NOOR_PUSH_TRANSPORT`` (an object with ``.send``, a callable,
    a transport class, or a dotted path to any of those -- the injection
    point for tests), then FCM from the environment. Raises
    :class:`PushNotConfigured` when nothing is configured.
    """
    candidate = transport
    if candidate is None:
        candidate = getattr(settings, "NOOR_PUSH_TRANSPORT", None)
    if candidate is None:
        return FcmPushTransport()  # raises PushNotConfigured if env unset
    if isinstance(candidate, str):
        candidate = import_string(candidate)
    if isinstance(candidate, type):
        candidate = candidate()
    if hasattr(candidate, "send"):
        return candidate
    if callable(candidate):
        return _CallableTransport(candidate)
    raise PushNotConfigured(
        "NOOR_PUSH_TRANSPORT is set but is neither a transport object "
        "with .send nor a callable.")


def send_push(user_id, title, body, data=None, transport=None):
    """Create a Notification (polling fallback) and best-effort push it.

    Returns ``{notification_id, push, polling: True, devices, sent, failed}``
    where ``push`` is one of ``sent|not_configured|no_device|failed``:

    * ``not_configured`` -- no transport passed/injected and FCM env is
      absent (checked first, so a missing config is reported even with no
      devices), or the transport raised :class:`PushNotConfigured`.
    * ``no_device`` -- transport available but the user has no *active*
      Device with a non-empty ``push_token``.
    * ``sent`` -- at least one device accepted the push.
    * ``failed`` -- devices exist, transport configured, every send failed.

    The Notification row is created in ALL cases, before any push attempt,
    so ``GET /api/v1/notifications/`` polling always sees it; its
    ``push_status`` records the outcome. ``data`` may carry
    ``kind``/``reference``/``category``/``screen``/``deep_link`` which are
    stored on the row. For event-matrix notifications (recipients,
    preferences, dedupe) use ``api_v1.notifications.notify_event`` instead;
    this stays the simple one-user primitive.
    """
    uid = _user_id_of(user_id)
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title is required")
    body = body or ""
    data = dict(data or {})
    note = Notification.objects.create(
        user_id=uid, title=title[:255], body=str(body),
        kind=str(data.get("kind", ""))[:60],
        reference=str(data.get("reference", ""))[:80],
        category=str(data.get("category", "") or data.get("kind", ""))[:60],
        screen=str(data.get("screen", ""))[:120],
        deep_link=str(data.get("deep_link", ""))[:300])
    result = {"notification_id": note.id, "push": "not_configured",
              "polling": True, "devices": 0, "sent": 0, "failed": 0}

    def _finish(status):
        result["push"] = status
        if note.push_status != status:
            note.push_status = status
            note.save(update_fields=["push_status"])
        return result

    try:
        transport = resolve_push_transport(transport)
    except PushNotConfigured:
        return _finish("not_configured")

    tokens = list(Device.objects.filter(user_id=uid, is_active=True)
                  .exclude(push_token="").exclude(push_token__isnull=True)
                  .values_list("push_token", flat=True))
    tokens = list(dict.fromkeys(t for t in tokens if t and t.strip()))
    result["devices"] = len(tokens)
    if not tokens:
        return _finish("no_device")
    for token in tokens:
        try:
            transport.send(token, title, str(body), data)
            result["sent"] += 1
        except PushNotConfigured:
            return _finish("not_configured")
        except Exception:
            result["failed"] += 1
    return _finish("sent" if result["sent"] else "failed")


# --------------------------------------------------------------------------
# 3. Private attachment storage
# --------------------------------------------------------------------------

MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
_ALLOWED_TYPES = {  # content_type -> allowed extensions
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "image/webp": {".webp"},
    "image/gif": {".gif"},
    "application/pdf": {".pdf"},
}


class StorageNotConfigured(Exception):
    """No usable attachment storage is configured for this environment."""


class StorageError(Exception):
    """A configured storage backend failed an operation."""


class AttachmentValidationError(ValueError):
    """ValueError carrying per-field messages in ``.fields`` (API error shape)."""

    def __init__(self, fields):
        self.fields = fields
        super().__init__("Attachment is not valid: " +
                         "; ".join(f"{k}: {' '.join(v)}" for k, v in fields.items()))


def validate_attachment(filename, content_type, size):
    """Images/PDF only, <= 5 MB, extension must match content type.

    Returns ``{filename, content_type, size}`` normalised, or raises
    :class:`AttachmentValidationError` (a ``ValueError``) with ``.fields``.
    Note: this checks declared type/extension/size only; sniffing magic
    bytes before live use is a coordinator hardening step.
    """
    fields = {}
    name = filename.strip() if isinstance(filename, str) else ""
    if not name:
        fields["filename"] = ["Required."]
    elif "/" in name or "\\" in name or name in (".", ".."):
        fields["filename"] = ["Must be a plain file name, not a path."]
    ctype = (content_type or "").split(";")[0].strip().lower() \
        if isinstance(content_type, str) else ""
    if ctype not in _ALLOWED_TYPES:
        fields["content_type"] = ["Only JPEG, PNG, WebP, GIF images or PDF are allowed."]
    elif name and "." in name:
        ext = "." + name.rsplit(".", 1)[-1].lower()
        if ext not in _ALLOWED_TYPES[ctype]:
            fields["filename"] = [f"Extension {ext} does not match {ctype}."]
    elif name:
        fields["filename"] = ["File name needs an extension matching its type."]
    if isinstance(size, bool) or not isinstance(size, int):
        fields["size"] = ["Size in bytes is required."]
    elif size <= 0:
        fields["size"] = ["File is empty."]
    elif size > MAX_ATTACHMENT_BYTES:
        fields["size"] = ["Maximum 5 MB."]
    if fields:
        raise AttachmentValidationError(fields)
    return {"filename": name, "content_type": ctype, "size": size}


def _new_storage_key(filename):
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return f"attachments/{uuid.uuid4().hex}{ext}"


class AttachmentStorage:
    """Private-by-default storage interface. No public URLs, ever.

    ``put(filename, data: bytes, content_type)`` validates, stores, and
    returns ``{storage_key, filename, content_type, size_bytes, private}``
    -- deliberately WITHOUT any URL. ``get(key) -> bytes``,
    ``delete(key) -> bool``, and ``signed_url(key, expires_in=300)`` for a
    short-lived authorised download link.
    """

    private = True

    def put(self, filename, data, content_type):  # pragma: no cover - interface
        raise NotImplementedError

    def get(self, storage_key):  # pragma: no cover - interface
        raise NotImplementedError

    def delete(self, storage_key):  # pragma: no cover - interface
        raise NotImplementedError

    def signed_url(self, storage_key, expires_in=300):  # pragma: no cover
        raise NotImplementedError


class LocalFakeStorage(AttachmentStorage):
    """In-memory storage for tests/dev only (data dies with the process).

    ``signed_url`` returns a ``local-fake://`` placeholder carrying an
    ``expires`` timestamp -- it is NOT a fetchable URL and enforces nothing;
    it exists so callers/tests can exercise the expiry-carrying shape.
    """

    private = True

    def __init__(self):
        self._objects = {}

    def put(self, filename, data, content_type):
        if not isinstance(data, (bytes, bytearray)):
            raise AttachmentValidationError({"file": ["Bytes are required."]})
        meta = validate_attachment(filename, content_type, len(data))
        key = _new_storage_key(meta["filename"])
        self._objects[key] = {"data": bytes(data), **meta}
        return {"storage_key": key, "filename": meta["filename"],
                "content_type": meta["content_type"],
                "size_bytes": meta["size"], "private": True}

    def get(self, storage_key):
        try:
            return self._objects[storage_key]["data"]
        except KeyError:
            raise StorageError("Attachment not found.") from None

    def delete(self, storage_key):
        return self._objects.pop(storage_key, None) is not None

    def signed_url(self, storage_key, expires_in=300):
        if storage_key not in self._objects:
            raise StorageError("Attachment not found.")
        expires = int(time.time()) + int(expires_in)
        return (f"local-fake://private/{storage_key}"
                f"?expires={expires}&signature=placeholder-not-a-real-url")


def _cloudinary_env():
    """Return (cloud_name, api_key, api_secret, any_set) from env.

    Supports ``CLOUDINARY_URL=cloudinary://<api_key>:<api_secret>@<cloud>``
    or the ``CLOUDINARY_CLOUD_NAME``/``CLOUDINARY_API_KEY``/
    ``CLOUDINARY_API_SECRET`` trio. Values are never logged.
    """
    url = os.environ.get("CLOUDINARY_URL", "").strip()
    if url:
        parsed = urllib.parse.urlparse(url)
        return (parsed.hostname or "",
                urllib.parse.unquote(parsed.username or ""),
                urllib.parse.unquote(parsed.password or ""), True)
    cloud = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    key = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    secret = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    return cloud, key, secret, bool(cloud or key or secret)


class CloudinaryStorage(AttachmentStorage):
    """Cloudinary signed-REST storage, stdlib only, ``type=authenticated``.

    Uploads are private (authenticated delivery, no public URL returned --
    the ``secure_url`` in Cloudinary's response is deliberately dropped).
    If env credentials are incomplete, construction raises
    :class:`StorageNotConfigured`. ``opener`` is injectable so tests can
    capture request construction without any network call.

    LIVE-USE WARNING: verify the private-download signature parameters in
    :meth:`signed_url` against current Cloudinary docs with a throwaway
    account before relying on download links; upload/destroy signing follows
    Cloudinary's documented ``sha1(sorted_params + api_secret)`` scheme.
    """

    private = True

    def __init__(self, cloud_name=None, api_key=None, api_secret=None,
                 opener=None, timeout=30):
        env_cloud, env_key, env_secret, _ = _cloudinary_env()
        self.cloud_name = cloud_name if cloud_name is not None else env_cloud
        self.api_key = api_key if api_key is not None else env_key
        self.api_secret = api_secret if api_secret is not None else env_secret
        if not (self.cloud_name and self.api_key and self.api_secret):
            raise StorageNotConfigured(
                "Cloudinary is not configured: set CLOUDINARY_URL or "
                "CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET.")
        self.opener = opener or urllib.request.urlopen
        self.timeout = timeout

    def __repr__(self):  # never leak the secret
        return f"CloudinaryStorage(cloud_name={self.cloud_name!r}, api_key='***')"

    def _sign(self, params):
        to_sign = "&".join(f"{k}={params[k]}" for k in sorted(params))
        return hashlib.sha1((to_sign + self.api_secret).encode()).hexdigest()

    def _post_multipart(self, url, fields, file_field=None, file_name=None,
                        file_data=None, content_type=None):
        boundary = f"noor-{uuid.uuid4().hex}"
        chunks = []
        for name, value in fields.items():
            chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                          f'name="{name}"\r\n\r\n{value}\r\n'.encode())
        if file_field is not None:
            chunks.append(
                f"--{boundary}\r\nContent-Disposition: form-data; "
                f'name="{file_field}"; filename="{file_name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n".encode()
                + file_data + b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode())
        request = urllib.request.Request(
            url, data=b"".join(chunks), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with self.opener(request, timeout=self.timeout) as resp:
                raw = resp.read() or b"{}"
                status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as exc:
            raise StorageError(f"Cloudinary rejected the request (HTTP {exc.code}).") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise StorageError("Cloudinary could not be reached.") from exc
        if status >= 300:
            raise StorageError(f"Cloudinary rejected the request (HTTP {status}).")
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            raise StorageError("Cloudinary returned an unreadable response.") from None

    def put(self, filename, data, content_type):
        if not isinstance(data, (bytes, bytearray)):
            raise AttachmentValidationError({"file": ["Bytes are required."]})
        meta = validate_attachment(filename, content_type, len(data))
        key = _new_storage_key(meta["filename"])
        public_id = key.rsplit(".", 1)[0]  # Cloudinary adds the format itself
        timestamp = int(time.time())
        signed = {"public_id": public_id, "timestamp": timestamp,
                  "type": "authenticated"}  # private: no public delivery
        fields = {**signed, "api_key": self.api_key,
                  "signature": self._sign(signed)}
        result = self._post_multipart(
            f"https://api.cloudinary.com/v1_1/{self.cloud_name}/auto/upload",
            fields, file_field="file", file_name=meta["filename"],
            file_data=bytes(data), content_type=meta["content_type"])
        stored_id = result.get("public_id") or public_id
        fmt = result.get("format") or meta["filename"].rsplit(".", 1)[-1].lower()
        # NOTE: result may contain secure_url -- intentionally NOT returned.
        return {"storage_key": f"{stored_id}.{fmt}",
                "filename": meta["filename"],
                "content_type": meta["content_type"],
                "size_bytes": meta["size"], "private": True}

    def signed_url(self, storage_key, expires_in=300):
        """Short-lived private-download URL (placeholder-grade, see class doc).

        Builds Cloudinary's signed private-download link carrying an
        ``expires_at`` unix timestamp ``expires_in`` seconds from now. The
        signature covers the download parameters; verify the exact parameter
        set against current Cloudinary docs before live use. Only hand the
        result to the authorised owner -- anyone holding it can download
        until it expires.
        """
        public_id, _, fmt = storage_key.rpartition(".")
        if not public_id or not fmt:
            raise StorageError("Bad storage key.")
        timestamp = int(time.time())
        params = {"expires_at": timestamp + int(expires_in), "format": fmt,
                  "public_id": public_id, "timestamp": timestamp,
                  "type": "authenticated"}
        query = {**params, "api_key": self.api_key,
                  "signature": self._sign(params)}
        return (f"https://api.cloudinary.com/v1_1/{self.cloud_name}"
                f"/image/download?{urllib.parse.urlencode(query)}")

    def get(self, storage_key):
        request = urllib.request.Request(self.signed_url(storage_key), method="GET")
        try:
            with self.opener(request, timeout=self.timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise StorageError("Attachment could not be downloaded.") from exc

    def delete(self, storage_key):
        public_id = storage_key.rpartition(".")[0] or storage_key
        timestamp = int(time.time())
        signed = {"invalidate": "true", "public_id": public_id,
                  "timestamp": timestamp, "type": "authenticated"}
        fields = {**signed, "api_key": self.api_key,
                  "signature": self._sign(signed)}
        result = self._post_multipart(
            f"https://api.cloudinary.com/v1_1/{self.cloud_name}/auto/destroy",
            fields)
        return result.get("result") == "ok"


def get_storage():
    """Pick storage by environment, honestly.

    Cloudinary if any Cloudinary env is set (incomplete config raises
    :class:`StorageNotConfigured` rather than silently falling back);
    otherwise the in-memory fake ONLY when ``NOOR_ALLOW_LOCAL_ATTACHMENTS=1``
    or ``DEBUG``; otherwise raise :class:`StorageNotConfigured` so production
    never silently stores attachments in process memory.
    """
    _, _, _, any_cloudinary = _cloudinary_env()
    if any_cloudinary:
        return CloudinaryStorage()
    if os.environ.get("NOOR_ALLOW_LOCAL_ATTACHMENTS") == "1" or \
            getattr(settings, "DEBUG", False):
        return LocalFakeStorage()
    raise StorageNotConfigured(
        "No attachment storage configured: set Cloudinary env, or "
        "NOOR_ALLOW_LOCAL_ATTACHMENTS=1 for local development only.")
