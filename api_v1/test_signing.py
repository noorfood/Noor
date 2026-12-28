"""Signing/PIN is removed: every legacy entry point is 410 Gone and
no flow requires signing (owner 2026-12-27, final cleanup).

Thumbprint unlock is login-only and device-side; the server must
never require a PIN, slide or thumbprint signature. These tests pin
the fence so the machinery cannot quietly come back as a gate.
"""
from django.test import SimpleTestCase

from . import signing
from .signing import SigningError


class SigningRemovedTests(SimpleTestCase):
    def assertGone(self, fn, *args, **kwargs):
        with self.assertRaises(SigningError) as ctx:
            fn(*args, **kwargs)
        err = ctx.exception
        self.assertEqual(err.status, 410)
        self.assertEqual(err.code, "signing_removed")
        self.assertIn("submit directly", err.message)
        self.assertEqual(err.fields, {})

    def test_device_key_and_challenge_are_gone(self):
        self.assertGone(signing.register_device_key, 1, "device-1", "ab" * 32)
        self.assertGone(signing.issue_challenge, 1, "device-1")
        self.assertGone(signing.verify_signature, 1, "device-1", "c1",
                        "ab" * 32, "pin")

    def test_pin_is_gone(self):
        self.assertGone(signing.set_pin, 1, "1234")
        self.assertGone(signing.verify_pin, 1, "1234")
        self.assertGone(signing.reset_pin, "md", 1)

    def test_password_reentry_signing_is_gone(self):
        # Factory reset checks the MD password directly; it does not
        # use this retired signing helper.
        self.assertGone(signing.verify_password_reentry, None, "x")

    def test_no_signing_methods_exist(self):
        self.assertEqual(signing.SIGN_METHODS, frozenset())

    def test_require_signing_is_a_noop(self):
        from .views import require_signing
        # Legacy fields from an old app build are ignored, never
        # verified, and never block the record.
        self.assertIsNone(require_signing(
            {"pin": "0000", "signature": "bad", "challenge_id": "x"},
            user=None, role="gm", request=None))
        self.assertIsNone(require_signing({}, None, "md", None))

    def test_gaps_signing_is_a_noop(self):
        from .gaps import _signing
        self.assertIsNone(_signing({"pin": "0000"}, user=None, request=None))
