"""Tests for api_v1.sync_push_storage. No network, no real keys: fake
transport/storage and injected fake openers capture request construction."""
import io
import json
import os
from unittest import mock

from django.test import TestCase, override_settings

from .models import Device, IdempotencyRecord, Notification
from .sync_push_storage import (
    MAX_ATTACHMENT_BYTES, AttachmentValidationError, CloudinaryStorage,
    FakePushTransport, FcmPushTransport, LocalFakeStorage, PushNotConfigured,
    StorageNotConfigured, get_storage, replay_sync_batch, send_push,
    validate_attachment,
)

ENV_KEYS = ["FCM_SERVER_KEY", "FCM_PROJECT_ID", "CLOUDINARY_URL",
            "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY",
            "CLOUDINARY_API_SECRET", "NOOR_ALLOW_LOCAL_ATTACHMENTS"]


def clean_env(**overrides):
    """patch.dict with all relevant keys removed, then overrides applied."""
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    env.update(overrides)
    return mock.patch.dict(os.environ, env, clear=True)


class FakeResponse(io.BytesIO):
    def __init__(self, payload, status=200):
        super().__init__(json.dumps(payload).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeOpener:
    """Records requests; returns a canned JSON payload. Never touches network."""

    def __init__(self, payload):
        self.payload = payload
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        return FakeResponse(self.payload)


def item(client_id="c1", key="k1", method="POST",
         endpoint="/api/v1/cleaning-jobs/", body=None):
    return {"client_id": client_id, "idempotency_key": key, "method": method,
            "endpoint": endpoint, "body": body if body is not None else {"qty": 1}}


class SyncReplayTests(TestCase):
    def test_accepted_dispatches_and_records(self):
        calls = []

        def dispatch(method, path, body, key):
            calls.append((method, path, body, key))
            return 201, {"data": {"id": 7}}

        results = replay_sync_batch(101, "raw_store", [item()], dispatch)
        self.assertEqual(results, [{"client_id": "c1", "status": "accepted",
                                    "status_code": 201,
                                    "response": {"data": {"id": 7}}}])
        self.assertEqual(calls, [("POST", "/api/v1/cleaning-jobs/", {"qty": 1}, "k1")])
        rec = IdempotencyRecord.objects.get(user_id=101, key="k1")
        self.assertEqual((rec.method, rec.path, rec.status_code),
                         ("POST", "/api/v1/cleaning-jobs/", 201))

    def test_duplicate_returns_stored_response_without_dispatch(self):
        replay_sync_batch(101, "raw_store", [item()],
                          lambda *a: (201, {"data": {"id": 7}}))

        def forbidden(*a):
            raise AssertionError("dispatch must not run for a duplicate")

        results = replay_sync_batch(101, "raw_store", [item()], forbidden)
        self.assertEqual(results[0]["status"], "duplicate")
        self.assertEqual(results[0]["status_code"], 201)
        self.assertEqual(results[0]["response"], {"data": {"id": 7}})

    def test_conflict_409_surfaced_and_not_recorded(self):
        calls = []

        def dispatch(*a):
            calls.append(a)
            return 409, {"code": "conflict", "message": "Already received."}

        for _ in range(2):  # retry re-surfaces conflict, never silent duplicate
            results = replay_sync_batch(101, "finished_store", [item()], dispatch)
            self.assertEqual(results[0]["status"], "conflict")
            self.assertEqual(results[0]["status_code"], 409)
        self.assertEqual(len(calls), 2)
        self.assertFalse(IdempotencyRecord.objects.filter(key="k1").exists())

    def test_server_error_not_recorded_then_retry_accepted(self):
        outcomes = iter([(500, {"code": "boom"}), (201, {"data": {"id": 9}})])
        first = replay_sync_batch(101, "gm", [item()], lambda *a: next(outcomes))
        self.assertEqual((first[0]["status"], first[0]["status_code"]), ("error", 500))
        self.assertFalse(IdempotencyRecord.objects.filter(key="k1").exists())
        second = replay_sync_batch(101, "gm", [item()], lambda *a: next(outcomes))
        self.assertEqual(second[0]["status"], "accepted")

    def test_other_4xx_is_error_and_not_recorded_for_retry(self):
        results = replay_sync_batch(101, "gm", [item()],
                                    lambda *a: (422, {"code": "validation_failed"}))
        self.assertEqual((results[0]["status"], results[0]["status_code"]),
                         ("error", 422))
        self.assertFalse(IdempotencyRecord.objects.filter(key="k1").exists())

    def test_bad_items_isolated_batch_continues(self):
        calls = []

        def dispatch(method, path, body, key):
            calls.append(key)
            return 201, {"data": {}}

        batch = [
            {"client_id": "bad-1"},                      # missing key/method/path
            item("good-1", "k-good-1"),
            "not-a-dict",
            item("bad-2", "k-bad-2", method="GET"),      # reads are not queued writes
            item("bad-3", "k-bad-3", body=[1, 2]),       # body must be an object
            item("good-2", "k-good-2", endpoint="/api/v1/bran/receipts/"),
        ]
        # also exercise the `path` alias on a good item
        batch[1] = {**batch[1], "path": batch[1].pop("endpoint")}
        results = replay_sync_batch(101, "raw_store", batch, dispatch)
        self.assertEqual([r["status"] for r in results],
                         ["error", "accepted", "error", "error", "error", "accepted"])
        self.assertEqual([r["client_id"] for r in results],
                         ["bad-1", "good-1", None, "bad-2", "bad-3", "good-2"])
        self.assertEqual(calls, ["k-good-1", "k-good-2"])
        self.assertIn("idempotency_key", results[0]["response"]["fields"])
        self.assertEqual(results[2]["status_code"], 422)

    def test_dispatch_exception_is_error_and_isolated(self):
        def dispatch(method, path, body, key):
            if key == "k-boom":
                raise RuntimeError("secret internal detail")
            return 201, {"data": {}}

        results = replay_sync_batch(
            101, "gm", [item("a", "k-boom"), item("b", "k-ok")], dispatch)
        self.assertEqual([r["status"] for r in results], ["error", "accepted"])
        self.assertEqual(results[0]["status_code"], 500)
        self.assertNotIn("secret internal detail", json.dumps(results[0]))


class PushTests(TestCase):
    def setUp(self):
        Device.objects.create(user_id=202, device_id="phone-1",
                              push_token="token-abc", platform="android")

    def test_fake_transport_sent_and_notification_created(self):
        fake = FakePushTransport()
        result = send_push(202, "Handover waiting", "Check the store.",
                           data={"kind": "handover", "reference": "HND-1"},
                           transport=fake)
        self.assertEqual(result["push"], "sent")
        self.assertTrue(result["polling"])
        self.assertEqual((result["devices"], result["sent"], result["failed"]),
                         (1, 1, 0))
        note = Notification.objects.get(pk=result["notification_id"])
        self.assertEqual((note.user_id, note.title, note.kind, note.reference),
                         (202, "Handover waiting", "handover", "HND-1"))
        self.assertEqual(fake.sent, [{"token": "token-abc",
                                      "title": "Handover waiting",
                                      "body": "Check the store.",
                                      "data": {"kind": "handover",
                                               "reference": "HND-1"}}])

    def test_not_configured_is_honest_but_polling_row_exists(self):
        with clean_env():
            result = send_push(202, "Title", "Body")  # no transport, no FCM env
        self.assertEqual(result["push"], "not_configured")
        self.assertTrue(result["polling"])
        self.assertTrue(Notification.objects.filter(
            pk=result["notification_id"], user_id=202).exists())

    def test_no_device_with_transport(self):
        fake = FakePushTransport()
        result = send_push(999, "Title", "Body", transport=fake)
        self.assertEqual(result["push"], "no_device")
        self.assertEqual(fake.sent, [])
        self.assertTrue(Notification.objects.filter(user_id=999).exists())

    def test_blank_push_token_counts_as_no_device(self):
        Device.objects.create(user_id=303, device_id="phone-2", push_token="")
        result = send_push(303, "T", "B", transport=FakePushTransport())
        self.assertEqual(result["push"], "no_device")

    def test_transport_failure_reported_failed_polling_intact(self):
        fake = FakePushTransport(fail_with=RuntimeError("down"))
        result = send_push(202, "Title", "Body", transport=fake)
        self.assertEqual((result["push"], result["sent"], result["failed"]),
                         ("failed", 0, 1))
        self.assertTrue(Notification.objects.filter(
            pk=result["notification_id"]).exists())

    def test_fcm_unconfigured_raises_never_fake_success(self):
        with clean_env():
            with self.assertRaises(PushNotConfigured):
                FcmPushTransport()
            with self.assertRaises(PushNotConfigured):  # partial config too
                FcmPushTransport(server_key="dummy-only")

    def test_fcm_request_construction_with_fake_opener(self):
        opener = FakeOpener({"name": "projects/p/messages/1"})
        transport = FcmPushTransport(server_key="dummy-key",
                                     project_id="dummy-project", opener=opener)
        out = transport.send("token-abc", "Title", "Body", {"count": 3})
        self.assertEqual(out, {"ok": True, "message_id": "projects/p/messages/1"})
        (request,) = opener.requests
        self.assertEqual(request.full_url,
                         "https://fcm.googleapis.com/v1/projects/"
                         "dummy-project/messages:send")
        self.assertEqual(request.get_header("Authorization"), "Bearer dummy-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["message"]["token"], "token-abc")
        self.assertEqual(payload["message"]["data"], {"count": "3"})  # strings
        self.assertNotIn("dummy-key", repr(transport))
        # Pop-up shape: notification+data, HIGH priority, and the app's
        # high-importance channel id (must match NoorMessagingService).
        self.assertEqual(payload["message"]["notification"],
                         {"title": "Title", "body": "Body"})
        android = payload["message"]["android"]
        self.assertEqual(android["priority"], "HIGH")
        self.assertEqual(android["notification"]["channel_id"], "noor")
        self.assertEqual(
            android["notification"]["notification_priority"], "PRIORITY_HIGH")
        self.assertEqual(android["notification"]["sound"], "default")


class StorageTests(TestCase):
    def test_local_fake_put_get_delete_private_no_url(self):
        storage = LocalFakeStorage()
        self.assertTrue(storage.private)
        stored = storage.put("receipt.png", b"\x89PNG-fake", "image/png")
        self.assertTrue(stored["private"])
        self.assertTrue(stored["storage_key"].endswith(".png"))
        self.assertNotIn("url", stored)
        self.assertNotIn("secure_url", stored)
        self.assertEqual(storage.get(stored["storage_key"]), b"\x89PNG-fake")
        signed = storage.signed_url(stored["storage_key"], expires_in=60)
        self.assertIn("expires=", signed)
        self.assertTrue(storage.delete(stored["storage_key"]))
        self.assertFalse(storage.delete(stored["storage_key"]))

    def test_validation_accepts_image_and_pdf(self):
        self.assertEqual(validate_attachment("a.JPG", "image/jpeg", 10),
                         {"filename": "a.JPG", "content_type": "image/jpeg",
                          "size": 10})
        self.assertEqual(validate_attachment("b.pdf", "application/pdf",
                                             MAX_ATTACHMENT_BYTES)["size"],
                         MAX_ATTACHMENT_BYTES)

    def test_validation_rejects_with_fields(self):
        cases = [
            ("evil.exe", "application/octet-stream", 10, "content_type"),
            ("big.png", "image/png", MAX_ATTACHMENT_BYTES + 1, "size"),
            ("empty.png", "image/png", 0, "size"),
            ("mismatch.pdf", "image/png", 10, "filename"),
            ("../escape.png", "image/png", 10, "filename"),
            ("noext", "image/png", 10, "filename"),
            ("", "image/png", 10, "filename"),
        ]
        for filename, ctype, size, field in cases:
            with self.subTest(filename=filename):
                with self.assertRaises(AttachmentValidationError) as ctx:
                    validate_attachment(filename, ctype, size)
                self.assertIsInstance(ctx.exception, ValueError)
                self.assertIn(field, ctx.exception.fields)

    def test_cloudinary_unconfigured_raises(self):
        with clean_env():
            with self.assertRaises(StorageNotConfigured):
                CloudinaryStorage()
            with self.assertRaises(StorageNotConfigured):  # partial trio
                CloudinaryStorage(cloud_name="dummy-cloud")

    @override_settings(DEBUG=False)
    def test_get_storage_refuses_local_in_production_shape(self):
        with clean_env():
            with self.assertRaises(StorageNotConfigured):
                get_storage()

    @override_settings(DEBUG=False)
    def test_get_storage_local_only_when_explicitly_allowed(self):
        with clean_env(NOOR_ALLOW_LOCAL_ATTACHMENTS="1"):
            self.assertIsInstance(get_storage(), LocalFakeStorage)

    @override_settings(DEBUG=True)
    def test_get_storage_local_in_debug(self):
        with clean_env():
            self.assertIsInstance(get_storage(), LocalFakeStorage)

    @override_settings(DEBUG=False)
    def test_get_storage_prefers_cloudinary_and_partial_config_raises(self):
        with clean_env(CLOUDINARY_URL="cloudinary://dummykey:dummysecret@dummy-cloud"):
            self.assertIsInstance(get_storage(), CloudinaryStorage)
        with clean_env(CLOUDINARY_CLOUD_NAME="dummy-cloud"):  # incomplete
            with self.assertRaises(StorageNotConfigured):
                get_storage()

    def test_cloudinary_url_env_parsing(self):
        with clean_env(CLOUDINARY_URL="cloudinary://dummykey:dummysecret@dummy-cloud"):
            storage = CloudinaryStorage()
        self.assertEqual(storage.cloud_name, "dummy-cloud")
        self.assertNotIn("dummysecret", repr(storage))

    def test_cloudinary_upload_request_construction_no_public_url(self):
        opener = FakeOpener({"public_id": "attachments/abc",
                             "format": "png",
                             "secure_url": "https://example.invalid/public.png"})
        storage = CloudinaryStorage(cloud_name="dummy-cloud",
                                    api_key="dummykey", api_secret="dummysecret",
                                    opener=opener)
        stored = storage.put("receipt.png", b"\x89PNG-fake", "image/png")
        self.assertEqual(stored["storage_key"], "attachments/abc.png")
        self.assertTrue(stored["private"])
        self.assertNotIn("url", stored)
        self.assertNotIn("secure_url", stored)
        (request,) = opener.requests
        self.assertEqual(request.full_url,
                         "https://api.cloudinary.com/v1_1/dummy-cloud/auto/upload")
        body = request.data
        self.assertIn(b'name="type"\r\n\r\nauthenticated', body)  # private
        self.assertIn(b'name="signature"', body)
        self.assertIn(b'name="api_key"\r\n\r\ndummykey', body)
        self.assertNotIn(b"dummysecret", body)  # secret only inside signature
        signed = storage.signed_url(stored["storage_key"], expires_in=120)
        self.assertIn("expires_at=", signed)
        self.assertIn("signature=", signed)
        self.assertNotIn("dummysecret", signed)
