"""Handover recipient binding (owner 2026-12-25).

Staff-to-staff handovers go to a fixed target role: omitted recipient +
exactly one active holder of that role -> server binds them; omitted +
several -> 422 choose recipient; supplied recipient with the wrong
role -> 422. Direct sales stay GM-submit only.
"""
import json

from django.test import TestCase

from accounts.models import User
from bag_stock.models import (FinishedHandover, ProductionTransfer,
                              SalesGoodsHandover)
from commerce.models import MoneyHandover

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


class HandoverRecipientTests(TestCase):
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
        from bag_stock.models import (BagPosition as _BP,
            FinishedProductionStock as _FPS, FinishedStoreStock as _FSS,
            SalesManagerStock as _SMS)
        from api_v1.models import OpeningBalance as _OB
        for _m in ("maize", "wheat"):
            for _loc in ("raw_store", "clean_store", "cleaning"):
                _BP.objects.update_or_create(material=_m, location=_loc,
                                             defaults={"bags": 10000})
            _FSS.objects.update_or_create(material=_m, pack_size_kg=10,
                                          defaults={"packs": 10000})
            _OB.objects.create(
                staff_id=getattr(self, "raw", self.md).pk,
                balance_type="bran_bags", material=_m, quantity=10000,
                delta=10000, entered_by_id=self.md.pk)
            for _u in (getattr(self, "sm", None), getattr(self, "gm", None),
                       getattr(self, "sm2", None)):
                if _u is not None:
                    _SMS.objects.update_or_create(officer=_u, material=_m,
                        pack_size_kg=10, defaults={"packs": 10000})
            if _m == "maize":
                for _u in (self.sm, self.gm):
                    _OB.objects.create(staff_id=_u.pk,
                        balance_type="money", material="",
                        quantity=10000000, delta=10000000,
                        entered_by_id=self.md.pk)
            if getattr(self, "prod", None) is not None:
                _FPS.objects.update_or_create(officer=self.prod,
                    material=_m, pack_size_kg=10,
                    defaults={"packs": 10000})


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

    def test_single_recipient_auto_bound(self):
        # Raw -> the one production officer, recipient omitted.
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(ProductionTransfer.objects.get(
            pk=r.json()["data"]["id"]).recipient_id, self.prod.pk)
        # Production -> the one finished store officer.
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 5})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(FinishedHandover.objects.get(
            pk=r.json()["data"]["id"]).recipient_id, self.fin.pk)
        # Money SM -> the one GM (route also server-set), GM -> the one MD.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "transfer", "amount": "5000"})
        self.assertEqual(r.status_code, 201, r.content)
        h = MoneyHandover.objects.get(pk=r.json()["data"]["id"])
        self.assertEqual((h.recipient_id, h.route),
                         (self.gm.pk, "sales_to_gm"))
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "transfer", "amount": "5000",
                       "source": "sales_manager_money"})
        self.assertEqual(r.status_code, 201, r.content)
        h = MoneyHandover.objects.get(pk=r.json()["data"]["id"])
        self.assertEqual((h.recipient_id, h.route), (self.md.pk, "gm_to_md"))

    def test_sales_handover_single_candidate_binds(self):
        # Finished -> SM/GM: with the GM suspended only the SM remains.
        self.gm.status = "suspended"; self.gm.save(update_fields=["status"])
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 3})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(SalesGoodsHandover.objects.get(
            pk=r.json()["data"]["id"]).recipient_id, self.sm.pk)

    def test_multiple_recipients_require_choice(self):
        make_user("prod2", "production")
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("recipient", r.json()["fields"])
        # Choosing one works.
        prod2 = User.objects.get(username="prod2")
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": prod2.pk})
        self.assertEqual(r.status_code, 201, r.content)
        # Finished -> SM/GM: one SM + one GM is already a choice.
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "wheat", "pack_size_kg": "10", "packs": 3})
        self.assertEqual(r.status_code, 422, r.content)
        for recip in (self.sm, self.gm):
            r = self.post("fin1", "/api/v1/sales-handovers/",
                          {"material": "wheat", "pack_size_kg": "10",
                           "packs": 3, "recipient": recip.pk})
            self.assertEqual(r.status_code, 201, r.content)

    def test_wrong_role_recipient_rejected(self):
        cases = [
            ("raw1", "/api/v1/production-handovers/",
             {"material": "maize", "bags": 10, "recipient": self.fin.pk}),
            ("prod1", "/api/v1/finished-handovers/",
             {"material": "maize", "pack_size_kg": "10", "packs": 5,
              "recipient": self.sm.pk}),
            ("fin1", "/api/v1/sales-handovers/",
             {"material": "wheat", "pack_size_kg": "10", "packs": 3,
              "recipient": self.prod.pk}),
            ("sm1", "/api/v1/money-handovers/",
             {"method": "transfer", "amount": "5000",
              "recipient": self.md.pk}),
            ("gm1", "/api/v1/money-handovers/",
             {"method": "transfer", "amount": "5000",
              "source": "direct_sales",
              "recipient": self.sm.pk}),
            # Sender as own recipient, and unknown recipient.
            ("raw1", "/api/v1/production-handovers/",
             {"material": "maize", "bags": 10, "recipient": self.raw.pk}),
            ("raw1", "/api/v1/production-handovers/",
             {"material": "maize", "bags": 10, "recipient": 99999}),
        ]
        for who, path, body in cases:
            r = self.post(who, path, body)
            self.assertEqual(r.status_code, 422, (who, path, r.content))
            self.assertIn("recipient", r.json()["fields"])
        self.assertEqual(ProductionTransfer.objects.count(), 0)
        self.assertEqual(MoneyHandover.objects.count(), 0)

    def test_direct_sale_gm_submit_only(self):
        from pricing.models import PriceConfig
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit="7500", effective_from="2026-12-01",
            created_by=self.md)
        body = {"material_type": "maize", "product_size": "10kg",
                "qty_sold": 1, "unit_price": "7500", "date": "2026-12-10",
                "amount_paid": "7500", "payment_method": "cash",
                "payment_status": "full", "buyer_name": "Walk-in"}
        self.assertEqual(self.post("md1", "/api/v1/direct-sales/",
                                   body).status_code, 403)
        r = self.post("gm1", "/api/v1/direct-sales/", body)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["commission_amount"], "0.00")
