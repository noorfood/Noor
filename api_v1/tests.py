import json
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from .models import ApiRecord
from .openapi import build_schema
from .registry import ENDPOINTS

PW = "DemoPass123!"


def make_user(username, role):
    from accounts.models import User
    mapping={'md':('md',None),'raw_store':('store_officer','raw'),'sales_manager':('sales_manager',None)}
    r,st=mapping.get(role,(role,None))
    u=User(username=username,full_name=username,role=r,store_type=st,status='active');u.set_password(PW);u.save();return u


class ApiTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.raw = make_user("raw1", "raw_store")
        self.sales = make_user("sales1", "sales_manager")

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW, "device_id": "dev-1"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def hdr(self, token, **extra):
        h = {"HTTP_AUTHORIZATION": f"Bearer {token}"}; h.update(extra); return h

    def test_registry_and_schema_coverage(self):
        self.assertGreaterEqual(len(ENDPOINTS), 161)  # v1 161 + v2 gap endpoints
        paths = {(e["method"], e["path"]) for e in ENDPOINTS}
        self.assertIn(("GET", "/api/v1/receipts/{code}/"), paths)
        self.assertIn(("POST", "/api/v1/targets/"), paths)
        self.assertIn(("PUT", "/api/v1/targets/"), paths)
        schema = build_schema()
        ops = sum(len(v) for v in schema["paths"].values())
        self.assertEqual(ops, len(ENDPOINTS))

    def test_login_me_refresh_rotation_logout(self):
        tokens = self.login("md1")
        r = self.client.get("/api/v1/auth/me/", **self.hdr(tokens["access"]))
        self.assertEqual(r.json()["data"]["role"], "md")
        r2 = self.client.post("/api/v1/auth/refresh/", data=json.dumps(
            {"refresh": tokens["refresh"], "device_id": "dev-1"}), content_type="application/json")
        self.assertEqual(r2.status_code, 200)
        # old refresh is revoked after rotation
        r3 = self.client.post("/api/v1/auth/refresh/", data=json.dumps(
            {"refresh": tokens["refresh"], "device_id": "dev-1"}), content_type="application/json")
        self.assertEqual(r3.status_code, 401)
        bad = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": "md1", "password": "wrong"}), content_type="application/json")
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(set(bad.json()), {"code", "message", "fields", "request_id"})

    def test_permissions(self):
        raw = self.login("raw1")["access"]
        # raw store cannot set prices (MD write) or read audit as staff
        r = self.client.post("/api/v1/prices/", data="{}", content_type="application/json", **self.hdr(raw))
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "forbidden_role")
        r = self.client.get("/api/v1/dashboards/md/", **self.hdr(raw))
        self.assertEqual(r.status_code, 403)
        r = self.client.get("/api/v1/dashboards/raw-store/", **self.hdr(raw))
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/v1/staff/")  # unauthenticated
        self.assertEqual(r.status_code, 401)

    def test_idempotency_replay_and_conflict(self):
        sales = self.login("sales1")["access"]
        h = self.hdr(sales, HTTP_IDEMPOTENCY_KEY="key-1")
        body = json.dumps({"name": "Demo Customer", "phone": "0801"})
        r1 = self.client.post("/api/v1/customers/", data=body, content_type="application/json", **h)
        r2 = self.client.post("/api/v1/customers/", data=body, content_type="application/json", **h)
        self.assertEqual(r1.status_code, 201); self.assertEqual(r1.json()["data"]["id"], r2.json()["data"]["id"])
        self.assertEqual(ApiRecord.objects.filter(kind="customers").count(), 1)
        r3 = self.client.post("/api/v1/customers/", data=json.dumps({"name": "Other"}),
                              content_type="application/json", **h)
        self.assertEqual(r3.status_code, 409)

    def test_pagination_and_public_receipt(self):
        md = self.login("md1")["access"]
        for i in range(5):
            ApiRecord.objects.create(kind="customers", reference=f"CUS-{i}", payload={"name": f"C{i}"})
        r = self.client.get("/api/v1/customers/?limit=2", **self.hdr(md))
        self.assertEqual(len(r.json()["data"]), 2); self.assertTrue(r.json()["next_cursor"])
        ApiRecord.objects.create(kind="reported-sales", reference="SAL-0204", status="paid",
                                 payload={"quantity": 3, "date": "2026-12-22", "customer": "Secret Name"})
        r = self.client.get("/api/v1/receipts/SAL-0204/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.json()["data"]), {"reference", "status", "status_label", "quantity", "unit", "unit_label", "quantity_label", "date", "verified"})
        self.assertFalse(r.json()["data"]["verified"])

    def test_health_and_config_public(self):
        self.assertEqual(self.client.get("/health/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/app/config/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/schema/").status_code, 200)
