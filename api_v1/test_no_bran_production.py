"""Owner 2026-12-27: production has nothing to do with bran."""
import json
from django.test import TestCase
from accounts.models import User
from production.models import BrandSale, BranReceipt
from .models import BranCollection, Notification
from .notifications import notify_event
from .test_custody_batch import make_user, PW


class NoBranProductionTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.tokens = {}
        for n in ("md1", "gm1", "raw1", "prod1"):
            r = self.client.post("/api/v1/auth/login/", data=json.dumps(
                {"username": n, "password": PW, "device_id": f"d-{n}"}),
                content_type="application/json")
            self.tokens[n] = r.json()["data"]["access"]
        self.receipt = BranReceipt.objects.create(
            date="2026-12-27", material_type="maize", qty_sacks=20,
            received_by=self.raw)
        # Legacy rows recorded by production must not show in his custody.
        BranReceipt.objects.create(date="2026-12-27", material_type="wheat",
                                   qty_sacks=3, received_by=self.prod)
        BrandSale.objects.create(date="2026-12-27", material_type="wheat",
                                 qty_sacks=1, buyer_name="X", price_per_sack=100,
                                 recorded_by=self.prod)

    def hdr(self, who):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}

    def get(self, who, path):
        return self.client.get(path, **self.hdr(who))

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json",
                                **self.hdr(who))

    def test_production_blocked_all_bran_endpoints(self):
        paths_get = ["/api/v1/bran/", "/api/v1/bran/receipts/",
                     "/api/v1/bran/sales/", "/api/v1/bran-receipts/",
                     f"/api/v1/bran-receipts/{self.receipt.pk}/",
                     "/api/v1/bran/collections/"]
        for path in paths_get:
            self.assertEqual(self.get("prod1", path).status_code, 403, path)
        body = {"material": "maize", "material_type": "maize",
                "qty_sacks": 1, "bags": 1, "customer_name": "A",
                "customer_phone": "0803", "buyer_name": "A"}
        for path in ("/api/v1/bran/receipts/", "/api/v1/bran/sales/",
                     "/api/v1/bran-receipts/", "/api/v1/bran/collections/"):
            self.assertEqual(self.post("prod1", path, body).status_code,
                             403, path)
        # Raw records, GM confirms, MD oversight remain.
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Amina",
                       "customer_phone": "08030000000", "bags": 2})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        self.assertEqual(self.get(
            "prod1", f"/api/v1/bran/collections/{cid}/").status_code, 403)
        self.assertEqual(self.post(
            "prod1", f"/api/v1/bran/collections/{cid}/confirm/",
            {"amount_paid": "1000"}).status_code, 403)
        self.assertEqual(self.get("md1", "/api/v1/bran/collections/")
                         .status_code, 200)
        self.assertEqual(self.post(
            "gm1", f"/api/v1/bran/collections/{cid}/confirm/",
            {"amount_paid": "1000", "total_amount": "1000", "payment_status": "full", "payment_method": "cash"})
            .status_code, 200)
        # Correction on bran by production blocked.
        self.assertEqual(self.post(
            "prod1", "/api/v1/record-corrections/",
            {"resource": "bran-receipts", "record_id": self.receipt.pk,
             "requested_change": "qty 19"}).status_code, 403)

    def test_no_bran_custody_history_or_notifications(self):
        data = self.get("prod1", "/api/v1/custody/me/").json()["data"]
        self.assertFalse([b for b in data["balances"]
                          if b["key"] == "bran_bags"])
        self.assertNotIn("total_bran_bags", data["totals"])
        self.assertFalse([h for h in data["history"]
                          if "bran" in str(h.get("kind", ""))
                          or h.get("balance_key") == "bran_bags"])
        # Raw still sees bran card.
        raw = self.get("raw1", "/api/v1/custody/me/").json()["data"]
        self.assertTrue([b for b in raw["balances"]
                         if b["key"] == "bran_bags"])
        # Even a direct targeted bran notify skips production.
        notify_event("bran_decided", actor=self.gm, sender=self.raw,
                     receiver=self.prod, reference="api:bran_collection:1")
        self.assertFalse(Notification.objects.filter(
            user_id=self.prod.pk, kind__startswith="bran").exists())
