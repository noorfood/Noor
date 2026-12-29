"""Stage 1 server fixes (2026-12-26): wrong signing proof is a plain
refusal never 500; every handover receiver can list/open; correction
notification deep link carries exact record_id + correction_id."""
import json
from datetime import date
from django.test import TestCase
from .test_handover_workflow import make_user, PW
from api_v1.models import Notification
from bag_stock.models import BagPosition, MillingRecord, SalesGoodsHandover


class Stage1ServerTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}
        from decimal import Decimal as _Dec
        from pricing.models import PriceConfig as _PC
        for _ch, _mat, _price in (
                ("sales_manager", "maize", "9000"),
                ("sales_manager", "wheat", "10000"),
                ("company", "maize", "7500"),
                ("company", "wheat", "8000")):
            _PC.objects.create(
                channel=_ch, material_type=_mat, product_size="10kg",
                price_per_unit=_Dec(_price),
                effective_from="2026-01-01", created_by=self.md)
        # Stage 2 opening stock fixture.
        from bag_stock.models import FinishedStoreStock as _FSS
        from api_v1.models import OpeningBalance as _OB
        for _m in ("maize", "wheat"):
            _FSS.objects.update_or_create(material=_m, pack_size_kg=10,
                                          defaults={"packs": 10000})
            _OB.objects.create(staff_id=self.raw.pk,
                balance_type="bran_bags", material=_m, quantity=10000,
                delta=10000, entered_by_id=self.md.pk)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def get(self, who, path):
        return self.client.get(path,
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def test_signing_removed_wrong_password_ignored(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=50)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10})
        hid = r.json()["data"]["id"]
        for body in ({"password": "wrong-password"}, {"pin": "9999"}):
            r = self.post("prod1",
                          f"/api/v1/production-handovers/{hid}/accept/", body)
            self.assertEqual(r.status_code, 200, r.content)  # signing removed
            self.assertNotEqual(r.status_code, 500)
        det = self.get("prod1", f"/api/v1/production-handovers/{hid}/")
        self.assertEqual(det.json()["data"]["status"], "accepted")

    def test_gm_recipient_lists_sales_handovers_and_bran_detail(self):
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 5, "pack_size_kg": 10,
                       "recipient_id": self.gm.pk})
        self.assertIn(r.status_code, (200, 201), r.content)
        lst = self.get("gm1", "/api/v1/sales-handovers/")
        self.assertEqual(lst.status_code, 200, lst.content)
        # Bran collection: GM receiver + raw recorder can open detail.
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "A",
                       "customer_phone": "0800", "bags": 2})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        for who in ("gm1", "raw1", "md1"):
            d = self.get(who, f"/api/v1/bran/collections/{cid}/")
            self.assertEqual(d.status_code, 200, (who, d.content))
        d = self.get("prod1", f"/api/v1/bran/collections/{cid}/")
        self.assertEqual(d.status_code, 403, d.content)

    def test_correction_notification_exact_record_id(self):
        m = MillingRecord.objects.create(
            officer=self.prod, date=date.today(), material="maize", bags=5, powder_kg=415)
        # Make correction id differ from record id.
        from api_v1.models import RecordCorrection
        RecordCorrection.objects.create(
            requested_by_id=self.prod.pk, resource="milling-records",
            record_id=m.pk, requested_change="x", status="rejected")
        r = self.post("prod1", "/api/v1/record-corrections/",
                      {"resource": "milling-records", "record_id": m.pk,
                       "requested_change": "bags 6", "reason": "Miscount",
                       "proposed_fields": {"bags": 6}})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        self.assertNotEqual(cid, m.pk)
        r = self.post("md1", f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        n = Notification.objects.filter(
            user_id=self.prod.pk, kind="correction_decided").latest("id")
        self.assertEqual(n.payload["record_id"], m.pk)
        self.assertEqual(n.payload["correction_id"], cid)
        self.assertEqual(n.payload["resource"], "milling-records")
        self.assertEqual(n.screen, "correction_detail")
        self.assertEqual(n.deep_link, f"noor://milling-records/{m.pk}")
