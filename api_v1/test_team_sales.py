"""Team members / team sales / SM custody cards (owner 2026-12-27).

Tasks 3-6: picker returns registered members with goods in hand;
team sale sold/returned at SM price + sales-team commission, full =
expected company amount, partial outstanding, money_in_hand
accumulates, no double debit, returns add back; promoter/driver use
SM price/commission; SM sold + expected cards per material.
"""
import json
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from bag_stock.models import SalesManagerStock
from commerce.models import MoneyHandover
from pricing.models import CommissionConfig, PriceConfig
from sales.models import SalesDistributionRecord, SalesPerson, SalesResult

PW = "DemoPass123!"


def make_user(username, role):
    mapping = {"md": ("md", None), "gm": ("manager", None),
               "sales_manager": ("sales_manager", None)}
    r, st = mapping[role]
    u = User(username=username, full_name=username.title(), role=r,
             store_type=st, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class TeamSalesTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in ("md1", "gm1", "sm1")}
        PriceConfig.objects.create(
            channel="sales_manager", material_type="maize",
            product_size="10kg", price_per_unit=Decimal("9000"),
            effective_from="2026-01-01", created_by=self.md)
        PriceConfig.objects.create(
            channel="sales_manager", material_type="wheat",
            product_size="10kg", price_per_unit=Decimal("10000"),
            effective_from="2026-01-01", created_by=self.md)
        CommissionConfig.objects.create(
            channel="sales_team", material_type="maize",
            product_size="10kg", commission_pct=Decimal("10"),
            effective_from="2026-01-01", created_by=self.md)
        CommissionConfig.objects.create(
            channel="sales_team", material_type="wheat",
            product_size="10kg", commission_pct=Decimal("5"),
            effective_from="2026-01-01", created_by=self.md)
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=20)
        SalesManagerStock.objects.create(
            officer=self.sm, material="wheat", pack_size_kg=10, packs=10)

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

    def member(self, name="Team One", channel="promoter"):
        r = self.post("sm1", "/api/v1/team-members/",
                      {"name": name, "channel": channel, "phone": "080"})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def give(self, member_id, qty, material="maize", **extra):
        body = {"sales_person_id": member_id, "material_type": material,
                "qty_given": qty}
        body.update(extra)
        r = self.post("sm1", "/api/v1/distributions/", body)
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def sm_packs(self, material="maize"):
        return SalesManagerStock.objects.get(
            officer=self.sm, material=material).packs

    def custody(self, who="sm1"):
        r = self.get(who, "/api/v1/custody/me/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    # ---------------------------------------------------------- task 3 --
    def test_picker_returns_registered_with_goods(self):
        # Registered by someone else (previous SM/MD): still in picker.
        other = SalesPerson.objects.create(
            name="Old Member", channel="driver", created_by=self.md)
        mine = self.member()
        # Alias spellings that used to lose the registration.
        r = self.post("sm1", "/api/v1/team-members/",
                      {"full_name": "Alias Member", "channel": "promoter",
                       "phone_number": "081"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["name"], "Alias Member")
        # Duplicate name returns the existing member, no second row.
        r = self.post("sm1", "/api/v1/team-members/",
                      {"name": "team one", "channel": "driver"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["id"], mine["id"])
        self.assertEqual(SalesPerson.objects.count(), 3)

        self.give(mine["id"], 4, "maize")
        self.give(mine["id"], 2, "wheat")
        r = self.get("sm1", "/api/v1/team-members/")
        self.assertEqual(r.status_code, 200, r.content)
        items = r.json()["data"]
        self.assertEqual({i["id"] for i in items},
                         {other.pk, mine["id"],
                          r.json()["data"][0]["id"]} | {i["id"] for i in items})
        row = [i for i in items if i["id"] == mine["id"]][0]
        self.assertEqual(row["goods_in_hand"],
                         {"wheat": 2, "maize": 4, "total": 6})
        self.assertEqual(row["full_name"], "Team One")
        # Member goods endpoint (both spellings).
        for path in (f"/api/v1/team-members/{mine['id']}/goods/",
                     f"/api/v1/team-sales/member-goods/"
                     f"?member_id={mine['id']}"):
            r = self.get("sm1", path)
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(r.json()["data"]["goods_in_hand"]["maize"], 4)

    # ---------------------------------------------------------- task 5 --
    def test_promoter_driver_price_and_commission_map_to_sm(self):
        r = self.post("md1", "/api/v1/prices/",
                      {"channel": "promoter", "material_type": "maize",
                       "product_size": "10kg", "price_per_unit": "9500",
                       "effective_from": "2026-06-01"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["channel"], "sales_manager")
        self.assertFalse(PriceConfig.objects.filter(
            channel__in=("promoter", "driver")).exists())
        r = self.post("md1", "/api/v1/commissions/",
                      {"channel": "driver", "material_type": "maize",
                       "product_size": "10kg", "commission_pct": "12",
                       "effective_from": "2026-06-01"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["channel"], "sales_team")
        self.assertFalse(CommissionConfig.objects.exclude(
            channel="sales_team").exists())

    def test_distribution_stamps_sm_price_ignores_client(self):
        m = self.member(channel="driver")
        dist = self.give(m["id"], 4, unit_price="1", commission_pct="99")
        self.assertEqual(dist["unit_price"], "9000.00")
        self.assertEqual(Decimal(dist["commission_pct"]), Decimal("10"))
        self.assertEqual(Decimal(str(dist["expected_return"])),
                         Decimal("32400.00"))
        self.assertEqual(dist["goods_in_hand"]["maize"], 4)
        self.assertEqual(self.sm_packs(), 16)

    # ---------------------------------------------------------- task 4 --
    def test_team_sale_full_no_double_debit_returns_add_back(self):
        m = self.member()
        self.give(m["id"], 10)
        self.assertEqual(self.sm_packs(), 10)
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "maize",
                       "qty_sold": 3, "qty_returned": 1,
                       "payment_status": "full",
                       "payment_method": "cash",
                       "unit_price": "1", "commission_pct": "99"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["unit_price"], "9000.00")
        self.assertEqual(d["gross_amount"], "27000.00")
        self.assertEqual(d["commission_amount"], "2700.00")
        self.assertEqual(d["company_due"], "24300.00")
        self.assertEqual(d["amount_received"], "24300.00")  # full = due
        self.assertEqual(d["outstanding_amount"], "0.00")
        self.assertEqual(d["goods_in_hand_before"], 10)
        self.assertEqual(d["goods_in_hand"]["maize"], 6)
        self.assertEqual(d["money_in_hand"], "24300.00")
        self.assertEqual(d["sales_balance"], "24300.00")
        # Sold not debited again; returned 1 adds back: 10 + 1 = 11.
        self.assertEqual(self.sm_packs(), 11)
        result = SalesResult.objects.get(pk=d["id"])
        self.assertEqual(result.net_due_to_company, Decimal("24300.00"))
        self.assertEqual(result.amount_returned, Decimal("24300.00"))

    def test_team_sale_partial_outstanding_and_blocks(self):
        m = self.member()
        self.give(m["id"], 5)
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"team_member_id": m["id"], "material_type": "maize",
                       "qty_sold": 2, "payment_status": "partial",
                       "amount_received": "10000"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["company_due"], "16200.00")
        self.assertEqual(d["outstanding_amount"], "6200.00")
        # Expected accumulates in full even though part was received.
        self.assertEqual(d["money_in_hand"], "16200.00")
        # Over member goods blocked.
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "maize",
                       "qty_sold": 99, "payment_status": "full"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "insufficient_balance")
        # Partial without amount, and over-payment, refused plainly.
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "maize",
                       "qty_sold": 1, "payment_status": "partial"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "maize",
                       "qty_sold": 1, "amount_received": "99999"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "payment_exceeds_company_due")
        # Role gate: GM/MD do not record team sales.
        for who in ("gm1", "md1"):
            r = self.post(who, "/api/v1/team-sales/",
                          {"member_id": m["id"], "material": "maize",
                           "qty_sold": 1, "payment_status": "full"})
            self.assertEqual(r.status_code, 403, r.content)

    def test_team_sale_fifo_across_distributions(self):
        m = self.member()
        d1 = self.give(m["id"], 2)
        d2 = self.give(m["id"], 3)
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "maize",
                       "qty_sold": 4, "qty_returned": 1,
                       "payment_status": "partial",
                       "amount_received": "10000"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(len(d["sales_result_ids"]), 2)
        self.assertEqual(
            [x["distribution_id"] for x in d["results"]],
            [d1["id"], d2["id"]])
        self.assertEqual(d["goods_in_hand"]["maize"], 0)
        self.assertEqual(self.sm_packs(), 20 - 5 + 1)

    def test_legacy_result_endpoint_stamps_and_accumulates(self):
        m = self.member(channel="driver")
        dist = self.give(m["id"], 4)
        r = self.post("sm1", f"/api/v1/distributions/{dist['id']}/results/",
                      {"qty_sold": 3, "qty_returned": 1,
                       "payment_status": "full",
                       "unit_price": "1", "commission_pct": "99"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["unit_price"], "9000.00")
        self.assertEqual(d["company_due"], "24300.00")
        self.assertEqual(d["amount_received"], "24300.00")
        self.assertEqual(d["money_in_hand"], "24300.00")
        self.assertEqual(self.sm_packs(), 20 - 4 + 1)
        # Returns-only result is valid.
        dist2 = self.give(m["id"], 2)
        r = self.post("sm1", f"/api/v1/distributions/{dist2['id']}/results/",
                      {"qty_sold": 0, "qty_returned": 2})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.sm_packs(), 20 - 4 + 1 - 2 + 2)

    def test_team_sale_without_price_plain_refusal(self):
        PriceConfig.objects.filter(material_type="wheat").delete()
        m = self.member()
        self.give(m["id"], 2, "wheat")
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "wheat",
                       "qty_sold": 1, "payment_status": "full"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "sales_manager_price_not_set")

    # ---------------------------------------------------------- task 6 --
    def test_sm_custody_sold_and_expected_cards(self):
        m = self.member()
        self.give(m["id"], 10, "maize")
        self.give(m["id"], 4, "wheat")
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": m["id"], "material": "maize",
                       "qty_sold": 3, "qty_returned": 1,
                       "payment_status": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        cust = self.custody()
        by_key = {b["unique_key"]: b for b in cust["balances"]}
        # Small two-word cards per material.
        self.assertEqual(by_key["sold_money_maize"]["label"], "Sold Maize")
        self.assertEqual(by_key["sold_money_maize"]["quantity"], 24300)
        self.assertEqual(by_key["sold_money_wheat"]["quantity"], 0)
        self.assertEqual(by_key["expected_goods_maize"]["label"],
                         "Expected Maize")
        # Unsold collected: SM 11 + member 6 = 17 packs x 8100.
        self.assertEqual(by_key["expected_goods_maize"]["quantity"], 137700)
        # Wheat: SM 6 + member 4 = 10 packs x 9500 (10000 less 5%).
        self.assertEqual(by_key["expected_goods_wheat"]["quantity"], 95000)
        self.assertEqual(by_key["money_in_hand"]["quantity"], 24300)
        self.assertEqual(by_key["commission_retained"]["quantity"], 2700)
        totals = cust["totals"]
        self.assertEqual(totals["sold_money_by_material"]["maize"],
                         "24300.00")
        self.assertEqual(totals["total_sold_money"], "24300.00")
        self.assertEqual(totals["total_expected_goods_money"], "232700.00")
        # History rows keyed to the new cards.
        keys = {h["balance_key"] for h in cust["history"]}
        self.assertIn("sold_money_maize", keys)
        # MD manager + expected include team goods/money.
        md = self.custody("md1")
        md_by = {b["unique_key"]: b["quantity"] for b in md["balances"]}
        self.assertEqual(md_by["manager_sales_maize"], 24300)
        self.assertEqual(md_by["expected_goods_maize"], 137700)
        # Money handover expected snapshot includes team company due.
        mh = MoneyHandover.objects.create(
            date="2026-12-27", sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash", amount=Decimal("24300"))
        self.assertEqual(mh.expected_amount, Decimal("24300.00"))
        self.assertEqual(mh.confirmation_flag, "exact")
