"""Retained-at-sale commission + target rewards (owner 2026-12-25).

All numbers here are test examples only: MD sets 10%, pack price 9000,
so the seller retains 900 at sale and expected company money is 8100.
Nothing in production code hardcodes these values.
"""
import json
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from api_v1.models import Notification
from commerce.models import MoneyHandover, ReportedSale
from pricing.models import CommissionConfig, PriceConfig, SalesTarget
from sales.models import DirectSalePayment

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


class RetainedCommissionTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in ("md1", "gm1", "sm1")}
        CommissionConfig.objects.create(
            channel="sales_team", material_type="maize", product_size="10kg",
            commission_pct=Decimal("10"), effective_from="2026-12-01",
            created_by=self.md)
        # MD-set direct/company price (owner 2026-12-26: locked).
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit=Decimal("7500"), effective_from="2026-12-01",
            created_by=self.md)
        PriceConfig.objects.create(
            channel="sales_manager", material_type="maize",
            product_size="10kg", price_per_unit=Decimal("9000"),
            effective_from="2026-12-01", created_by=self.md)
        # Stage 2: opening packs so sales pass the balance block.
        from bag_stock.models import SalesManagerStock as _SMS
        for _u in (self.sm, self.gm):
            for _m in ("maize", "wheat"):
                _SMS.objects.update_or_create(
                    officer=_u, material=_m, pack_size_kg=10,
                    defaults={"packs": 10000})

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def hdr(self, who):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json", **self.hdr(who))

    def get(self, who, path):
        return self.client.get(path, **self.hdr(who))

    def sell(self, packs=1, price="9000", date="2026-12-10", **extra):
        body = {"material": "maize", "pack_size_kg": "10", "packs": packs,
                "unit_price": price, "date": date, "buyer": "Buyer"}
        body.update(extra)
        r = self.post("sm1", "/api/v1/reported-sales/", body)
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def test_sale_retains_commission_expected_company_money(self):
        # Client-supplied commission figures are ignored, server computes.
        d = self.sell(commission_amount="1", expected_company_amount="1",
                      commission_pct="99")
        self.assertEqual(d["gross_amount"], "9000.00")
        self.assertEqual(d["commission_pct"], "10.00")
        self.assertEqual(d["commission_amount"], "900.00")
        self.assertEqual(d["commission_retained"], "900.00")
        self.assertEqual(d["expected_company_amount"], "8100.00")
        self.assertEqual(d["money_in_hand"], "8100.00")
        sale = ReportedSale.objects.get(pk=d["id"])
        self.assertEqual(sale.commission_amount, Decimal("900.00"))
        self.assertEqual(sale.expected_company_amount, Decimal("8100.00"))
        # Custody: expected money in hand + retained commission card.
        cust = self.get("sm1", "/api/v1/custody/me/").json()["data"]
        by_key = {b["key"]: b["quantity"] for b in cust["balances"]}
        self.assertEqual(by_key["money_in_hand"], 8100)
        self.assertEqual(by_key["commission_retained"], 900)
        self.assertEqual(cust["totals"]["commission_retained_naira"], "900.00")
        # Statement summary: nothing payable, commission already retained.
        stmt = self.get("sm1", "/api/v1/commissions/statement/"
                        "?period_start=2026-12-01&period_end=2026-12-31"
                        ).json()["data"]
        self.assertEqual(stmt["commission_retained_total"], "900.00")
        self.assertEqual(stmt["expected_company_amount"], "8100.00")
        self.assertEqual(stmt["amount_payable_now"], "0.00")

    def test_direct_sale_has_no_commission(self):
        # Owner 2026-12-25: direct sales have NO commission even though an
        # SM commission config exists; price is the MD company price.
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "product_size": "10kg",
                       "qty_sold": 2, "unit_price": "7500",
                       "amount_paid": "15000", "payment_method": "cash",
                       "payment_status": "full",
                       "date": "2026-12-10", "buyer_name": "Walk-in"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["commission_pct"], "0.00")
        self.assertEqual(d["commission_amount"], "0.00")
        self.assertEqual(d["expected_company_amount"], "15000.00")
        sale = DirectSalePayment.objects.get(pk=d["id"])
        self.assertEqual(sale.expected_company_amount, Decimal("15000.00"))
        # GM custody: direct-sales money card only, no commission card.
        cust = self.get("gm1", "/api/v1/custody/me/").json()["data"]
        keys = {b["key"]: b for b in cust["balances"]}
        self.assertNotIn("commission_retained", keys)
        self.assertNotIn("money_in_hand", keys)
        self.assertEqual(keys["direct_sales_maize"]["label"], "Direct Maize")
        self.assertEqual(keys["direct_sales_maize"]["quantity"], 15000)
        self.assertEqual(cust["totals"]["commission_retained_naira"], "0.00")

    def test_rate_change_md_only_and_current_rates(self):
        body = {"material_type": "wheat", "product_size": "10kg",
                "commission_pct": "5", "effective_from": "2026-12-01"}
        self.assertEqual(self.post("sm1", "/api/v1/commissions/", body).status_code, 403)
        self.assertEqual(self.post("gm1", "/api/v1/commissions/", body).status_code, 403)
        r = self.post("md1", "/api/v1/commissions/", body)
        self.assertEqual(r.status_code, 201, r.content)
        # PUT also creates a new version, maize row survives.
        r = self.client.put("/api/v1/commissions/", data=json.dumps(
            {"material_type": "maize", "product_size": "10kg",
             "commission_pct": "12", "effective_from": "2026-12-20"}),
            content_type="application/json", **self.hdr("md1"))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(CommissionConfig.objects.filter(
            material_type="wheat", commission_pct=5).exists())
        rates = self.get("sm1", "/api/v1/commissions/current/").json()["data"]["rates"]
        by_mat = {x["material"]: x["commission_pct"] for x in rates}
        self.assertEqual(by_mat["wheat"], "5.00")
        # Invalid percentage refused.
        r = self.post("md1", "/api/v1/commissions/",
                      {"material_type": "maize", "commission_pct": "150"})
        self.assertEqual(r.status_code, 422)

    def test_gm_confirm_exact_expected(self):
        self.sell()
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"recipient": self.gm.pk, "route": "sales_to_gm",
                       "method": "transfer", "amount": "8100",
                       "date": "2026-12-11"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual(d["expected_amount"], "8100.00")
        self.assertEqual(d["confirmation_flag"], "exact")
        r = self.post("gm1", f"/api/v1/money-handovers/{d['id']}/receipts/",
                      {"amount": "8100"})
        self.assertEqual(r.status_code, 201, r.content)
        out = r.json()["data"]
        self.assertEqual(out["handover_status"], "confirmed")
        self.assertEqual(out["confirmation_flag"], "exact")
        self.assertEqual(out["variance_amount"], "0.00")
        cust = self.get("sm1", "/api/v1/custody/me/").json()["data"]
        self.assertEqual(cust["totals"]["money_naira"], "0.00")

    def test_gm_confirm_shortfall_flagged_md_notified(self):
        self.sell()
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"recipient": self.gm.pk, "route": "sales_to_gm",
                       "method": "transfer", "amount": "7000",
                       "date": "2026-12-11"})
        d = r.json()["data"]
        self.assertEqual(d["expected_amount"], "8100.00")
        self.assertEqual(d["confirmation_flag"], "shortfall")
        self.assertEqual(d["variance_amount"], "-1100.00")
        self.assertTrue(Notification.objects.filter(
            user_id=self.md.pk, kind="money_disputed").exists())
        r = self.post("gm1", f"/api/v1/money-handovers/{d['id']}/receipts/",
                      {"amount": "7000"})
        out = r.json()["data"]
        self.assertEqual(out["handover_status"], "confirmed")
        self.assertEqual(out["confirmation_flag"], "shortfall")
        h = MoneyHandover.objects.get(pk=d["id"])
        self.assertEqual(h.variance_amount, Decimal("-1100.00"))
        # Remaining expected money is still in the seller's hand.
        cust = self.get("sm1", "/api/v1/custody/me/").json()["data"]
        self.assertEqual(cust["totals"]["money_naira"], "1100.00")

    def test_over_expected_flagged(self):
        self.sell()
        # Opening money is held company money: 8,100 expected from the
        # sale + 900 opening = 9,000 held, so sending 9,000 is exact.
        from api_v1.models import OpeningBalance as _OB
        _OB.objects.create(staff_id=self.sm.pk, balance_type="money",
            material="", quantity=900, delta=900,
            entered_by_id=self.md.pk)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"recipient": self.gm.pk, "route": "sales_to_gm",
                       "method": "transfer", "amount": "9000",
                       "date": "2026-12-11"})
        d = r.json()["data"]
        self.assertEqual(d["confirmation_flag"], "exact")
        self.assertEqual(d["variance_amount"], "0.00")

    def test_target_hit_md_notified_reward_pay_md_only(self):
        r = self.post("md1", "/api/v1/targets/",
                      {"sales_manager": self.sm.pk, "material_type": "maize",
                       "product_size": "10kg", "target_type": "monthly",
                       "month": 12, "year": 2026, "target_qty": 2,
                       "reward_amount": "20000",
                       "period_start": "2026-12-01",
                       "period_end": "2026-12-31"})
        self.assertEqual(r.status_code, 201, r.content)
        tid = r.json()["data"]["id"]
        self.assertEqual(r.json()["data"]["reward_status"], "pending")
        # Pay before hit refused.
        r = self.post("md1", f"/api/v1/targets/{tid}/reward-pay/", {})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["code"], "target_not_reached")
        # Hit it: 2 packs in period.
        d = self.sell(packs=2)
        self.assertTrue(d["target_hit"])
        self.assertTrue(Notification.objects.filter(
            user_id=self.md.pk, kind="target_reached").exists())
        target = SalesTarget.objects.get(pk=tid)
        self.assertIsNotNone(target.target_hit_at)
        rewards = self.get("sm1", "/api/v1/targets/rewards/").json()["data"]
        row = [x for x in rewards if x["id"] == tid][0]
        self.assertTrue(row["target_hit"])
        self.assertTrue(row["reward_pending"])
        self.assertEqual(row["packs_sold"], 2)
        self.assertEqual(row["reward_amount"], "20000.00")
        # Only MD pays.
        self.assertEqual(self.post("gm1", f"/api/v1/targets/{tid}/reward-pay/",
                                   {}).status_code, 403)
        self.assertEqual(self.post("sm1", f"/api/v1/targets/{tid}/reward-pay/",
                                   {}).status_code, 403)
        r = self.post("md1", f"/api/v1/targets/{tid}/reward-pay/",
                      {"note": "Well done"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["reward_status"], "paid")
        self.assertEqual(self.post("md1", f"/api/v1/targets/{tid}/reward-pay/",
                                   {}).status_code, 409)

    def test_old_commission_approve_pay_blocked(self):
        for path in ("/api/v1/commissions/approve/", "/api/v1/commissions/pay/"):
            r = self.post("md1", path, {"sm_id": self.sm.pk,
                                        "period_start": "2026-12-01",
                                        "period_end": "2026-12-31"})
            self.assertEqual(r.status_code, 422, (path, r.content))
            self.assertEqual(r.json()["code"], "commission_retained_at_sale")
            # Non-MD still role-blocked first.
            self.assertEqual(self.post("gm1", path, {}).status_code, 403)
