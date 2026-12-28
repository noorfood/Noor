"""Retired signing/PIN machinery — fenced off, never required.

Owner rule (2026-12-27, confirmed 2026-12-28): there is no slide,
PIN or thumbprint signing of records. Staff submit/approve directly
after the normal authenticated role check. Thumbprint/biometric
unlock is login-only and device-side; the server never asks for,
verifies or stores a signature, PIN or device signing key.

This module keeps the old public names only so stale imports fail
loudly and uniformly: every entry point raises
``SigningError(410, "signing_removed", ...)``. No flow may call these
functions as a gate — ``views.require_signing`` and ``gaps._signing``
are deliberate no-ops that ignore legacy signing fields/headers sent
by old app builds. The legacy HTTP endpoints
(``/api/v1/auth/signing/*``, ``/api/v1/auth/pin/*``,
``/api/v1/auth/password/reentry/``) stay in the registry solely so
they can answer 410 Gone with the standard error shape
``{code, message, fields, request_id}`` instead of a bare 404.
"""

GONE_STATUS = 410
GONE_CODE = "signing_removed"
GONE_MESSAGE = (
    "Signing is removed. Records submit directly; no PIN, slide or "
    "thumbprint signing is required. Thumbprint unlock is login-only "
    "on the device."
)

# No signing methods exist any more (kept for stale imports).
SIGN_METHODS = frozenset()


class SigningError(Exception):
    """Refusal carrying HTTP status, stable code, message and fields."""

    def __init__(self, status, code, message, fields=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.fields = fields or {}


def _gone(*_args, **_kwargs):
    raise SigningError(GONE_STATUS, GONE_CODE, GONE_MESSAGE)


# Legacy entry points: all gone, none may gate a business flow.
register_device_key = _gone
issue_challenge = _gone
verify_signature = _gone
set_pin = _gone
verify_pin = _gone
reset_pin = _gone
verify_password_reentry = _gone
