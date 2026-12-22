"""Signing challenge-response + PIN lockout tests. Fictional keys/PINs only."""
import hashlib
import hmac
from datetime import datetime, timedelta, timezone as dt_timezone

from django.test import TestCase

from . import signing
from .models import ApiRecord, Device
from .signing import SigningError

USER_ID = 9101
OTHER_USER_ID = 9102
DEVICE_ID = "fictional-device-1"
# Fictional test keys (32 bytes each) -- never used outside these tests.
KEY_HEX = "0123456789abcdef" * 4
WRONG_KEY_HEX = "fedcba9876543210" * 4
T0 = datetime(2026, 12, 22, 10, 0, tzinfo=dt_timezone.utc)


def sign(key_hex, challenge):
    return hmac.new(bytes.fromhex(key_hex), challenge.encode(),
                    hashlib.sha256).hexdigest()


class SigningTestCase(TestCase):
    def setUp(self):
        signing.register_device_key(USER_ID, DEVICE_ID, KEY_HEX)

    def assertSigningError(self, status, code, fn, *args, **kwargs):
        with self.assertRaises(SigningError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.status, status)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception


class ChallengeTests(SigningTestCase):
    def test_happy_path_and_signing_event_recorded(self):
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        self.assertEqual(len(issued["challenge"]), 64)  # 32 bytes hex
        self.assertEqual(issued["expires_at"],
                         (T0 + timedelta(minutes=5)).isoformat())
        # Challenge is not stored in plaintext; only its sha256.
        record = ApiRecord.objects.get(kind="sign_challenge",
                                       reference=issued["challenge_id"])
        self.assertNotIn(issued["challenge"], str(record.payload))
        self.assertEqual(record.payload["challenge_sha256"],
                         hashlib.sha256(issued["challenge"].encode()).hexdigest())
        self.assertFalse(record.payload["used"])

        result = signing.verify_signature(
            USER_ID, DEVICE_ID, issued["challenge_id"],
            sign(KEY_HEX, issued["challenge"]), "fingerprint", now=T0)
        self.assertTrue(result["verified"])
        record.refresh_from_db()
        self.assertTrue(record.payload["used"])
        event = ApiRecord.objects.get(kind="signing_event")
        self.assertEqual(event.owner_id, USER_ID)
        self.assertEqual(event.payload["method"], "fingerprint")
        self.assertEqual(event.payload["device_id"], DEVICE_ID)
        self.assertEqual(event.payload["challenge_id"], issued["challenge_id"])
        self.assertEqual(event.payload["time"], T0.isoformat())

    def test_replay_fails(self):
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        signature = sign(KEY_HEX, issued["challenge"])
        signing.verify_signature(USER_ID, DEVICE_ID, issued["challenge_id"],
                                 signature, "pin", now=T0)
        self.assertSigningError(
            409, "challenge_replayed", signing.verify_signature,
            USER_ID, DEVICE_ID, issued["challenge_id"], signature, "pin", now=T0)
        self.assertEqual(ApiRecord.objects.filter(kind="signing_event").count(), 1)

    def test_expired_challenge_fails(self):
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        signature = sign(KEY_HEX, issued["challenge"])
        self.assertSigningError(
            422, "challenge_expired", signing.verify_signature,
            USER_ID, DEVICE_ID, issued["challenge_id"], signature, "pin",
            now=T0 + timedelta(minutes=5))  # at expiry: already dead
        self.assertFalse(ApiRecord.objects.filter(kind="signing_event").exists())

    def test_wrong_key_signature_fails_and_does_not_consume(self):
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        self.assertSigningError(
            403, "invalid_signature", signing.verify_signature,
            USER_ID, DEVICE_ID, issued["challenge_id"],
            sign(WRONG_KEY_HEX, issued["challenge"]), "pin", now=T0)
        # Correct signature still works afterwards.
        result = signing.verify_signature(
            USER_ID, DEVICE_ID, issued["challenge_id"],
            sign(KEY_HEX, issued["challenge"]), "pin", now=T0)
        self.assertTrue(result["verified"])

    def test_wrong_device_and_wrong_user_fail(self):
        signing.register_device_key(USER_ID, "fictional-device-2", KEY_HEX)
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        signature = sign(KEY_HEX, issued["challenge"])
        self.assertSigningError(
            403, "challenge_device_mismatch", signing.verify_signature,
            USER_ID, "fictional-device-2", issued["challenge_id"], signature,
            "pin", now=T0)
        self.assertSigningError(
            403, "challenge_device_mismatch", signing.verify_signature,
            OTHER_USER_ID, DEVICE_ID, issued["challenge_id"], signature,
            "pin", now=T0)

    def test_unknown_challenge_and_bad_method_and_bad_hex(self):
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        signature = sign(KEY_HEX, issued["challenge"])
        self.assertSigningError(
            404, "challenge_not_found", signing.verify_signature,
            USER_ID, DEVICE_ID, "no-such-challenge", signature, "pin", now=T0)
        self.assertSigningError(
            422, "bad_signature_method", signing.verify_signature,
            USER_ID, DEVICE_ID, issued["challenge_id"], signature, "retina",
            now=T0)
        self.assertSigningError(
            422, "invalid_signature", signing.verify_signature,
            USER_ID, DEVICE_ID, issued["challenge_id"], "not-hex!", "pin", now=T0)

    def test_issue_requires_registered_key(self):
        self.assertSigningError(
            422, "device_key_not_registered", signing.issue_challenge,
            OTHER_USER_ID, "unregistered-device", now=T0)

    def test_key_rotation_invalidates_outstanding_challenge(self):
        issued = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        signing.register_device_key(USER_ID, DEVICE_ID, WRONG_KEY_HEX)
        self.assertSigningError(
            403, "device_key_changed", signing.verify_signature,
            USER_ID, DEVICE_ID, issued["challenge_id"],
            sign(WRONG_KEY_HEX, issued["challenge"]), "pin", now=T0)
        # A fresh challenge under the new key verifies.
        fresh = signing.issue_challenge(USER_ID, DEVICE_ID, now=T0)
        self.assertTrue(signing.verify_signature(
            USER_ID, DEVICE_ID, fresh["challenge_id"],
            sign(WRONG_KEY_HEX, fresh["challenge"]), "pin", now=T0)["verified"])

    def test_register_device_key_validation(self):
        self.assertSigningError(
            422, "weak_device_key", signing.register_device_key,
            USER_ID, DEVICE_ID, "abcd" * 4)  # only 8 bytes
        self.assertSigningError(
            422, "invalid_device_key", signing.register_device_key,
            USER_ID, DEVICE_ID, "zz" * 32)
        result = signing.register_device_key(USER_ID, DEVICE_ID, KEY_HEX.upper())
        self.assertTrue(result["registered"])
        self.assertNotIn(KEY_HEX, str(result))  # key never echoed
        device = Device.objects.get(user_id=USER_ID, device_id=DEVICE_ID)
        self.assertEqual(device.public_key, KEY_HEX)  # normalized lowercase


class PinTests(SigningTestCase):
    PIN = "7391"

    def test_set_and_verify_pin_hashed_at_rest_one_record(self):
        signing.set_pin(USER_ID, self.PIN, now=T0)
        self.assertTrue(signing.verify_pin(USER_ID, self.PIN, now=T0))
        record = ApiRecord.objects.get(kind="pin_state", owner_id=USER_ID)
        self.assertNotEqual(record.payload["pin_hash"], self.PIN)
        self.assertNotIn(self.PIN, record.payload["pin_hash"])
        # Re-setting replaces the same single record.
        signing.set_pin(USER_ID, "4826", now=T0)
        self.assertEqual(
            ApiRecord.objects.filter(kind="pin_state", owner_id=USER_ID).count(), 1)
        self.assertTrue(signing.verify_pin(USER_ID, "4826", now=T0))
        self.assertSigningError(422, "invalid_pin", signing.verify_pin,
                                USER_ID, self.PIN, now=T0)

    def test_verify_pin_not_set(self):
        self.assertSigningError(422, "pin_not_set", signing.verify_pin,
                                USER_ID, self.PIN, now=T0)

    def test_weak_and_malformed_pins_rejected(self):
        for bad in ("1234", "1111", "0000", "0123", "9876", "2580",
                    "123", "12345", "12a4", "", 7391, None):
            with self.subTest(pin=bad):
                with self.assertRaises(SigningError) as ctx:
                    signing.set_pin(USER_ID, bad, now=T0)
                self.assertEqual(ctx.exception.status, 422)
                self.assertIn(ctx.exception.code, ("weak_pin", "invalid_pin"))
        self.assertFalse(
            ApiRecord.objects.filter(kind="pin_state", owner_id=USER_ID).exists())

    def test_five_wrong_attempts_lock_and_lock_expires(self):
        signing.set_pin(USER_ID, self.PIN, now=T0)
        for attempt in range(1, 5):
            error = self.assertSigningError(
                422, "invalid_pin", signing.verify_pin,
                USER_ID, "0001", now=T0 + timedelta(seconds=attempt))
            self.assertEqual(error.fields["attempts_remaining"], [5 - attempt])
        # 5th wrong attempt engages the 15-minute lock.
        locked_at = T0 + timedelta(seconds=5)
        self.assertSigningError(423, "pin_locked", signing.verify_pin,
                                USER_ID, "0001", now=locked_at)
        # Correct PIN is still refused while locked.
        self.assertSigningError(
            423, "pin_locked", signing.verify_pin, USER_ID, self.PIN,
            now=locked_at + timedelta(minutes=14))
        # After the lock expires the correct PIN works and the counter resets.
        self.assertTrue(signing.verify_pin(
            USER_ID, self.PIN, now=locked_at + timedelta(minutes=15)))
        record = ApiRecord.objects.get(kind="pin_state", owner_id=USER_ID)
        self.assertEqual(record.payload["failed_attempts"], 0)
        self.assertIsNone(record.payload["locked_until"])

    def test_success_resets_attempt_counter(self):
        signing.set_pin(USER_ID, self.PIN, now=T0)
        for _ in range(4):
            self.assertSigningError(422, "invalid_pin", signing.verify_pin,
                                    USER_ID, "0001", now=T0)
        self.assertTrue(signing.verify_pin(USER_ID, self.PIN, now=T0))
        for _ in range(4):  # would lock here if the counter had not reset
            self.assertSigningError(422, "invalid_pin", signing.verify_pin,
                                    USER_ID, "0001", now=T0)
        self.assertTrue(signing.verify_pin(USER_ID, self.PIN, now=T0))

    def test_md_only_reset_clears_pin_and_lock(self):
        signing.set_pin(USER_ID, self.PIN, now=T0)
        for _ in range(5):
            with self.assertRaises(SigningError):
                signing.verify_pin(USER_ID, "0001", now=T0)
        for role in ("gm", "sales_manager", None):
            with self.subTest(role=role):
                self.assertSigningError(403, "forbidden_role", signing.reset_pin,
                                        role, USER_ID, now=T0)
        self.assertTrue(signing.reset_pin("md", USER_ID, now=T0)["pin_reset"])
        self.assertSigningError(422, "pin_not_set", signing.verify_pin,
                                USER_ID, self.PIN, now=T0)
        # User can set a fresh PIN after MD reset (lock is gone too).
        signing.set_pin(USER_ID, "4826", now=T0)
        self.assertTrue(signing.verify_pin(USER_ID, "4826", now=T0))
        # Reset is idempotent for a user with no PIN state.
        self.assertTrue(signing.reset_pin("md", OTHER_USER_ID, now=T0)["pin_reset"])


class PasswordReentryTests(SigningTestCase):
    def test_password_reentry(self):
        from accounts.models import User
        user = User(username="fictional-signer", full_name="Fictional Signer",
                    role="sales_manager", status="active")
        user.set_password("FictionalPass123!")
        user.save()
        self.assertTrue(
            signing.verify_password_reentry(user, "FictionalPass123!"))
        self.assertSigningError(422, "invalid_password",
                                signing.verify_password_reentry,
                                user, "wrong-password")
        self.assertSigningError(422, "invalid_password",
                                signing.verify_password_reentry, None, "x")
