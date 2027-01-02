"""Receipt QR (owner 2026-12-25): real signed payload, scannable, verifiable.

Payload round-trip, tamper rejection, legacy typed reference still works,
serializer carries qr_payload so the app can render the QR immediately.
"""
import json
from urllib.parse import quote

from django.test import TestCase

from accounts.models import User
from api_v1.qr import parse_payload, payload_for_obj
from commerce.models import ReportedSale

PW = "DemoPass123!"


class QrReceiptTests(TestCase):
    def setUp(self):
        u = User(username="sm1", full_name="Sm One", role="sales_manager",
                 status="active")
        from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
        h = PBKDF2PasswordHasher(); h.iterations = 1000
        u.password_hash = make_password(PW, hasher=h); u.save()
        self.sm = u
        from bag_stock.models import SalesManagerStock
        SalesManagerStock.objects.create(officer=u, material="maize",
                                         pack_size_kg=10, packs=100)
        from pricing.models import PriceConfig
        md = User(username="md1", full_name="Md One", role="md",
                  status="active")
        md.password_hash = u.password_hash; md.save()
        PriceConfig.objects.create(
            channel="sales_manager", material_type="maize",
            product_size="10kg", price_per_unit="5000",
            effective_from="2020-01-01", created_by=md)
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": "sm1", "password": PW, "device_id": "dev-sm1"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        self.hdr = {"HTTP_AUTHORIZATION":
                    f"Bearer {r.json()['data']['access']}"}

    def _sale(self):
        r = self.client.post("/api/v1/reported-sales/", data=json.dumps(
            {"material": "maize", "pack_size_kg": "10", "packs": 2,
             "unit_price": "5000", "total": "10000", "buyer": "Buyer B"}),
            content_type="application/json", **self.hdr)
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def test_sale_carries_signed_qr_payload(self):
        data = self._sale()
        payload = data["qr_payload"]
        self.assertTrue(payload.startswith("NOOR1|m:commerce.ReportedSale:"))
        self.assertLessEqual(len(payload), 60)  # low QR version, big modules
        self.assertEqual(parse_payload(payload),
                         f"m:commerce.ReportedSale:{data['id']}")

    def test_scan_verify_round_trip(self):
        data = self._sale()
        r = self.client.get(
            f"/api/v1/receipts/{quote(data['qr_payload'], safe='')}/",
            **self.hdr)
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertTrue(out["verified"])
        self.assertEqual(out["quantity"], 2)
        self.assertEqual(out["qr_payload"], data["qr_payload"])
        self.assertEqual(out["reference"], data["reference"])

    def test_tampered_payload_rejected_plainly(self):
        data = self._sale()
        bad = data["qr_payload"][:-1] + (
            "0" if data["qr_payload"][-1] != "0" else "1")
        self.assertEqual(parse_payload(bad), "invalid")
        r = self.client.get(f"/api/v1/receipts/{quote(bad, safe='')}/",
                            **self.hdr)
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("not a genuine Noor receipt",
                      r.json()["message"])

    def test_forged_id_with_old_signature_rejected(self):
        data = self._sale()
        forged = data["qr_payload"].replace(
            f":{data['id']}|", f":{data['id'] + 100}|")
        r = self.client.get(f"/api/v1/receipts/{quote(forged, safe='')}/",
                            **self.hdr)
        self.assertEqual(r.status_code, 422, r.content)

    def test_legacy_typed_reference_still_works_unverified(self):
        data = self._sale()
        r = self.client.get(f"/api/v1/receipts/{data['reference']}/",
                            **self.hdr)
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertFalse(out["verified"])
        self.assertEqual(out["qr_payload"], data["qr_payload"])

    def test_public_typed_reference_leaks_nothing(self):
        # Unauthenticated lookup by guessed reference: safe fields only,
        # no record fields and no genuine signed qr_payload to reprint.
        data = self._sale()
        r = self.client.get(f"/api/v1/receipts/{data['reference']}/")
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(set(out), {"reference", "status", "status_label", "quantity",
                                    "unit", "unit_label",
                                    "quantity_label", "date", "verified"})
        self.assertFalse(out["verified"])

    def test_unknown_reference_404(self):
        r = self.client.get("/api/v1/receipts/ZZZ-999999/", **self.hdr)
        self.assertEqual(r.status_code, 404, r.content)

    def test_payload_for_obj_none_safe(self):
        self.assertIsNone(payload_for_obj(None))
        self.assertIsNone(parse_payload("https://example.com/x"))
        self.assertIsNone(parse_payload(""))
