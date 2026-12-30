"""Operational name-adding (owner 2026-12-26).

Adding a supplier/cleaner/customer/warehouse name is operational
work for the owning role. Regression: master-data POST/PATCH had been
tightened to MD-only, so the raw store (procurement) officer adding a
supplier got 403 and the name never reached the list.
"""
import json

from django.test import TestCase

from accounts.models import User
from api_v1.models import ApiRecord
from finished_store.models import Warehouse

PW = "DemoPass123!"


def make_user(username, role):
    mapping = {"md": ("md", None), "gm": ("manager", None),
               "raw_store": ("store_officer", "raw"),
               "finished_store": ("store_officer", "finished"),
               "production": ("production_officer", None),
               "sales_manager": ("sales_manager", None)}
    r, st = mapping[role]
    u = User(username=username, full_name=username.title(), role=r,
             store_type=st, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class NameAddingTests(TestCase):
    def setUp(self):
        for name, role in (("md1", "md"), ("gm1", "gm"), ("raw1", "raw_store"),
                           ("prod1", "production"), ("fin1", "finished_store"),
                           ("sm1", "sales_manager")):
            make_user(name, role)
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def post(self, who, path, body=None):
        return self.client.post(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def names(self, who, path):
        r = self.get(who, path)
        self.assertEqual(r.status_code, 200, r.content)
        return [row.get("name") for row in r.json()["data"]]

    def test_raw_officer_adds_supplier_and_sees_it_in_list(self):
        r = self.post("raw1", "/api/v1/suppliers/",
                      {"name": "Alhaji Grain Co", "phone": "0803",
                       "location": "Kano"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["name"], "Alhaji Grain Co")
        self.assertIn("Alhaji Grain Co",
                      self.names("raw1", "/api/v1/suppliers/?limit=100"))
        # Duplicate add returns the same record, no second row.
        r2 = self.post("raw1", "/api/v1/suppliers/",
                       {"name": "alhaji grain co", "phone": "0803"})
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.json()["data"]["id"], r.json()["data"]["id"])
        self.assertEqual(
            ApiRecord.objects.filter(kind="suppliers").count(), 1)

    def test_each_owning_role_adds_and_lists(self):
        cases = [
            ("raw1", "cleaners", "Cleaner Musa"),
            ("raw1", "customers", "Bran Buyer Aisha"),
            ("sm1", "customers", "Sale Customer Bello"),
            ("gm1", "customers", "Direct Customer Chidi"),
        ]
        for who, kind, name in cases:
            r = self.post(who, f"/api/v1/{kind}/",
                          {"name": name, "phone": "0800",
                           "location": "Kano"})
            self.assertEqual(r.status_code, 201, (kind, r.content))
            self.assertEqual(r.json()["data"]["name"], name)
            self.assertIn(name, self.names(who, f"/api/v1/{kind}/?limit=100"))
        # Warehouses are MD master data; all roles can list.
        r = self.post("fin1", "/api/v1/warehouses/",
                      {"name": "Kaduna Warehouse"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Kaduna Warehouse", "state": "Kaduna"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("Kaduna Warehouse",
                      self.names("fin1", "/api/v1/warehouses/?limit=100"))

    def test_aliases_and_blank_name(self):
        r = self.post("raw1", "/api/v1/suppliers/",
                      {"full_name": "Alias Supplier",
                       "phone_number": "0809", "area": "Zaria"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual((data["name"], data["phone"], data["location"]),
                         ("Alias Supplier", "0809", "Zaria"))
        r = self.post("raw1", "/api/v1/suppliers/", {"name": "  "})
        self.assertEqual(r.status_code, 422, r.content)

    def test_wrong_roles_still_blocked(self):
        # Other staff cannot add another role's names; products/pack-sizes
        # remain MD-only master data.
        self.assertEqual(self.post("sm1", "/api/v1/suppliers/",
                                   {"name": "x"}).status_code, 403)
        self.assertEqual(self.post("prod1", "/api/v1/suppliers/",
                                   {"name": "x"}).status_code, 403)
        # Machine list removed (owner 2026-12-27): plain 410 for all.
        self.assertEqual(self.post("prod1", "/api/v1/machines/",
                                   {"name": "x"}).status_code, 410)
        self.assertEqual(self.get("prod1", "/api/v1/machines/").status_code,
                         410)
        self.assertEqual(self.post("sm1", "/api/v1/warehouses/",
                                   {"name": "x"}).status_code, 403)
        self.assertEqual(self.post("fin1", "/api/v1/customers/",
                                   {"name": "x"}).status_code, 403)
        for kind in ("products", "pack-sizes"):
            self.assertEqual(self.post("raw1", f"/api/v1/{kind}/",
                                       {"name": "x"}).status_code, 403)
            self.assertEqual(self.post("md1", f"/api/v1/{kind}/",
                                       {"name": f"MD {kind}"}).status_code,
                             201)
