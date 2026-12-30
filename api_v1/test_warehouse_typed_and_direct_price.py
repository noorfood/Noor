"""Typed warehouse delivery + direct-sale price lookup (2026-12-27).

1. Warehouse delivery: typed warehouse_name + state + receiver/driver,
   no warehouse_id in output, and NO Warehouse record created.
   A warehouse_id is ignored; the typed name always wins.
2. Direct-sale price bug: app showed locked company price
   maize 9000 / wheat 10000 from prices/ but saving said the MD had
   not set it. Lookup must tolerate channel aliases/case, material
   case, size variants and a future effective_from, on both the
   price endpoint and the sale save.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from bag_stock.models import FinishedStoreStock, SalesManagerStock
from finished_store.models import Warehouse, WarehouseDelivery
from pricing.models import PriceConfig
from sales.models import DirectSalePayment

PW = "DemoPass123!"


def make_user(username, role):
    mapping = {"md": ("md", None), "gm": ("manager", None),
               "finished_store": ("store_officer", "finished")}
    r, st = mapping[role]
    u = User(username=username, full_name=username.title(), role=r,
             store_type=st, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class TypedWarehouseAndDirectPriceTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.fin = make_user("fin1", "finished_store")
        self.tokens = {n: self.login(n) for n in ("md1", "gm1", "fin1")}
        for mat in ("maize", "wheat"):
            FinishedStoreStock.objects.update_or_create(
                material=mat, pack_size_kg=10, defaults={"packs": 100})
            SalesManagerStock.objects.update_or_create(
                officer=self.gm, material=mat, pack_size_kg=10,
                defaults={"packs": 100})

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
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

    def create_price_as_app(self, material, price, effective=None,
                            channel="company", size="10kg"):
        """Exactly the app New-price payload (screen 98)."""
        r = self.post("md1", "/api/v1/prices/", {
            "channel": channel, "product_size": size,
            "material_type": material,
            "price_per_unit": str(price),
            "effective_from": (effective or date.today()).isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def direct_sale(self, material, qty=2, price="0", **over):
        body = {"material_type": material, "qty_sold": qty,
                "unit_price": price,
                "total_sale_value": str(Decimal(price) * qty),
                "product_size": "10kg", "buyer_name": "Walk-in Buyer",
                "amount_paid": str(Decimal(price) * qty),
                "payment_method": "cash",
                "amount_received_cash": str(Decimal(price) * qty),
                "amount_received_transfer": "0",
                "payment_type": "full",
                "date": date.today().isoformat()}
        body.update(over)
        return self.post("gm1", "/api/v1/direct-sales/", body)

    # ------------------------------------------------ warehouse ----
    def _warehouse(self, name="Typed Kaduna Depot", state="Kaduna"):
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": name, "state": state})
        self.assertEqual(r.status_code, 201, r.content)
        # MD warehouse prices must be set before goods go out.
        r2 = self.client.put(
            "/api/v1/warehouse-prices/",
            data='{"maize_price": "8000", "wheat_price": "8500"}',
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens['md1']}")
        self.assertEqual(r2.status_code, 200, r2.content)
        return r.json()["data"]["id"]

    def test_typed_warehouse_name_no_record_created(self):
        wid = self._warehouse()
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": wid,
            "receiver_name": "Receiver B", "receiver_phone": "0802",
            "driver_name": "Driver A", "driver_phone": "0801",
            "quantity": 5, "material": "maize"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["warehouse_name"], "Typed Kaduna Depot")
        self.assertEqual(d["warehouse_id"], wid)
        self.assertEqual(d["state"], "Kaduna")
        self.assertEqual(d["supply_to"], "Receiver B")
        delivery = WarehouseDelivery.objects.get(pk=d["id"])
        self.assertEqual(delivery.warehouse_id, wid)
        listed = self.get("fin1", "/api/v1/warehouse-deliveries/")
        row = [x for x in listed.json()["data"] if x["id"] == d["id"]][0]
        self.assertEqual(row["warehouse_name"], "Typed Kaduna Depot")
        r = self.post("gm1", f"/api/v1/warehouse-deliveries/{d['id']}/verify/",
                      {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 95)
        # Legacy typed-name delivery remains readable.
        legacy = WarehouseDelivery.objects.create(
            date=date.today(), warehouse_name="Old Typed Depot",
            state="Kano", material_type="maize", quantity=1,
            recorded_by=self.fin, driver_name="D", driver_phone="0",
            supply_to="Receiver", supply_to_phone="0800")
        detail = self.get("gm1", f"/api/v1/warehouse-deliveries/{legacy.pk}/")
        self.assertEqual(detail.json()["data"]["warehouse_name"],
                         "Old Typed Depot")

    def test_warehouse_id_ignored_typed_name_wins(self):
        wh = Warehouse.objects.create(name="Existing Depot",
                                      state="Kano State")
        self._warehouse("Price Setter Depot", "Kano")
        # warehouse_id is the picker choice; typed override ignored.
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse": wh.pk, "warehouse_name": "Typed Override",
            "state": "Kaduna", "supply_to": "Receiver",
            "supply_to_phone": "0803", "driver_name": "Driver",
            "driver_phone": "0809", "quantity": 2,
            "material_type": "wheat"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["warehouse_id"], wh.pk)
        self.assertEqual(d["warehouse_name"], "Existing Depot")

    def test_string_warehouse_is_typed_name_not_id(self):
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse": "String Named Depot", "state": "Sokoto",
            "supply_to": "Receiver", "supply_to_phone": "0804",
            "driver_name": "Driver", "driver_phone": "0809",
            "quantity": 1, "material_type": "maize"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("warehouse_id", r.json()["fields"])

    def test_no_warehouse_name_state_or_id_refused(self):
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "supply_to": "Receiver", "supply_to_phone": "0805",
            "quantity": 1, "material_type": "maize"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("warehouse_id", r.json()["fields"])
        self.assertEqual(WarehouseDelivery.objects.count(), 0)

    # ------------------------------------------------ direct price ----
    def test_price_created_via_api_as_app_both_materials(self):
        self.create_price_as_app("maize", "9000")
        self.create_price_as_app("wheat", "10000")
        r = self.get("gm1", "/api/v1/direct-sales/price/")
        self.assertEqual(r.json()["data"]["prices"],
                         {"wheat": "10000.00", "maize": "9000.00"})
        for material, price in (("maize", "9000"), ("wheat", "10000")):
            r = self.get("gm1",
                         f"/api/v1/direct-sales/price/?material={material}")
            self.assertEqual(r.json()["data"]["unit_price"],
                             f"{price}.00")
            r = self.direct_sale(material, qty=2, price=price)
            self.assertEqual(r.status_code, 201, r.content)
            d = r.json()["data"]
            self.assertEqual(d["unit_price"], f"{price}.00")
            self.assertEqual(d["total_sale_value"],
                             f"{Decimal(price) * 2}.00")
        self.assertEqual(DirectSalePayment.objects.count(), 2)

    def test_future_effective_price_still_saves_both_materials(self):
        future = date.today() + timedelta(days=30)
        self.create_price_as_app("maize", "9000", effective=future)
        self.create_price_as_app("wheat", "10000", effective=future)
        # Future prices are not effective early anywhere.
        r = self.get("gm1", "/api/v1/direct-sales/price/")
        self.assertEqual(r.json()["data"]["prices"],
                         {"wheat": None, "maize": None})
        self.assertIsNone(PriceConfig.get_active_price(
            "company", "maize", "10kg", date.today()))

    def test_effective_price_wins_over_future_price(self):
        self.create_price_as_app(
            "maize", "8000",
            effective=date.today() - timedelta(days=7))
        self.create_price_as_app(
            "maize", "9000",
            effective=date.today() + timedelta(days=7))
        r = self.get("gm1", "/api/v1/direct-sales/price/?material=maize")
        self.assertEqual(r.json()["data"]["unit_price"], "8000.00")
        r = self.direct_sale("maize", qty=1, price="8000")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["unit_price"], "8000.00")

    def test_price_create_aliases_and_size_variants(self):
        # Channel/material/size spellings normalised on create.
        row = self.create_price_as_app(
            "Maize", "9000", channel="direct", size="10 kg")
        self.assertEqual((row["channel"], row["material_type"],
                          row["product_size"]),
                         ("company", "maize", "10kg"))
        row = self.create_price_as_app(
            "WHEAT", "10000", channel="Company Direct", size="10.0")
        self.assertEqual((row["channel"], row["material_type"],
                          row["product_size"]),
                         ("company", "wheat", "10kg"))
        # Sale-side variants find them.
        r = self.direct_sale("MAIZE", qty=1, price="9000",
                             product_size="10 kg")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["product_size"], "10kg")
        r = self.direct_sale("wheat", qty=1, price="10000",
                             product_size=10)
        self.assertEqual(r.status_code, 201, r.content)
        r = self.get("gm1",
                     "/api/v1/direct-sales/price/?material=Maize"
                     "&product_size=10%20kg")
        self.assertEqual(r.json()["data"]["unit_price"], "9000.00")

    def test_legacy_stored_price_spellings_found(self):
        # Rows stored before normalisation (bypass save()).
        self.create_price_as_app("maize", "9000")
        self.create_price_as_app("wheat", "10000")
        PriceConfig.objects.filter(material_type="maize").update(
            channel="direct", material_type="Maize",
            product_size="10 kg")
        PriceConfig.objects.filter(material_type="wheat").update(
            channel="gm", material_type="Wheat", product_size="10.0")
        r = self.get("gm1", "/api/v1/direct-sales/price/")
        self.assertEqual(r.json()["data"]["prices"],
                         {"wheat": "10000.00", "maize": "9000.00"})
        for material, price in (("maize", "9000"), ("wheat", "10000")):
            r = self.direct_sale(material, qty=1, price=price)
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(r.json()["data"]["unit_price"], f"{price}.00")

    def test_no_price_still_clear_422(self):
        r = self.direct_sale("maize", qty=1, price="9000")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "direct_price_not_set")
        r = self.get("gm1", "/api/v1/direct-sales/price/?material=maize")
        self.assertIsNone(r.json()["data"]["unit_price"])
