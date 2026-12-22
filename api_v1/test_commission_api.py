"""Commission statement wiring tests (workstream D).

Pure tests need no DB:  python -m unittest api_v1.test_commission_api
Record-backed test needs Django:  python manage.py test api_v1.test_commission_api
"""
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal

from api_v1.commission_api import build_statement

D = Decimal
START, END = date(2026, 12, 7), date(2026, 12, 13)  # window ends 20 Dec
TIERS = [(D("1.00"), D("3")), (D("1.20"), D("5"))]


def build(**kw):
    base = dict(sm_id=1, period_start=START, period_end=END, packs_sold=50,
                collected_cash=D("450000"), target_packs=50,
                allowance_pct=D("10"), bonus_tiers=TIERS,
                pack_price=D("9000"))
    base.update(kw)
    return build_statement(**base)


class TestAntiStacking(unittest.TestCase):
    def test_single_pack_9000_no_double_count(self):
        # 9,000 pack, 10% allowance = 900 kept, factory net 8,100.
        # 3% bonus is on the 8,100 net (243), NOT on 9,000 (270) and
        # never on gross+allowance again.
        st = build(packs_sold=1, collected_cash=D("9000"), target_packs=1)
        self.assertEqual(st["gross"], "9000.00")
        self.assertEqual(st["allowance_total"], "900.00")
        self.assertEqual(st["net_expected"], "8100.00")
        self.assertEqual(st["bonus_base"], "8100.00")
        self.assertEqual(st["bonus_amount"], "243.00")
        self.assertEqual(st["total_payable"], "1143.00")  # 12.7% of gross
        proof = st["anti_double_count"]
        self.assertTrue(
            proof["allowance_plus_bonus_plus_factory_net_equals_collected"])
        self.assertEqual(D(st["allowance_total"]) + D(st["bonus_amount"])
                         + D(st["factory_net_from_collected"]),
                         D(st["collected"]))

    def test_worked_example_matches_engine(self):
        # 60 sold, 5 returned in period, 450,000 collected in window.
        st = build(packs_sold=60, returns_packs=5)
        self.assertEqual(st["net_packs"], 55)
        self.assertTrue(st["target_met"])
        self.assertTrue(st["bonus_payable"])
        self.assertEqual(st["allowance_total"], "45000.00")
        self.assertEqual(st["bonus_base"], "405000.00")
        self.assertEqual(st["bonus_amount"], "12150.00")
        self.assertEqual(st["total_payable"], "57150.00")
        self.assertEqual(st["uncollected"], "45000.00")

    def test_higher_tier_replaces_not_stacks(self):
        st = build(packs_sold=60, collected_cash=D("540000"))
        self.assertEqual(st["bonus_pct_applied"], "5")  # not 3+5
        self.assertEqual(st["bonus_amount"], "24300.00")  # 5% x 486,000

    def test_fixed_bonus_xor_tiers(self):
        st = build(bonus_tiers=(), fixed_bonus=D("20000"))
        self.assertEqual(st["bonus_amount"], "20000.00")
        with self.assertRaises(ValueError):
            build(fixed_bonus=D("20000"))  # tiers also set


class TestTargetWindowReturnsCredit(unittest.TestCase):
    def test_target_not_met_bonus_zero_allowance_stands(self):
        st = build(packs_sold=30, collected_cash=D("270000"))
        self.assertFalse(st["target_met"])
        self.assertFalse(st["bonus_payable"])
        self.assertEqual(st["bonus_amount"], "0.00")
        self.assertEqual(st["allowance_total"], "27000.00")
        self.assertTrue(st["allowance_payable"])
        self.assertEqual(st["total_payable"], "27000.00")

    def test_seven_day_window_in_and_out(self):
        inside = build(collected_cash=[(date(2026, 12, 20), D("450000"))])
        outside = build(collected_cash=[(date(2026, 12, 21), D("450000"))])
        self.assertEqual(inside["window_end"], "2026-12-20")
        self.assertEqual(inside["bonus_amount"], "12150.00")
        self.assertEqual(outside["bonus_amount"], "0.00")
        self.assertFalse(outside["bonus_payable"])  # target met, cash late
        self.assertEqual(outside["allowance_total"], "45000.00")
        self.assertEqual(outside["collected_after_window"], "450000.00")

    def test_returns_reduce_packs_and_collected(self):
        # 52 sold, 3 returned with 27,000 cash refunded: net 49 packs
        # drops below target; collected base falls by the refund.
        st = build(packs_sold=52, collected_cash=D("468000"),
                   returns_packs=3, returns_cash=D("27000"))
        self.assertEqual(st["net_packs"], 49)
        self.assertEqual(st["collected"], "441000.00")
        self.assertEqual(st["allowance_total"], "44100.00")
        self.assertEqual(st["bonus_amount"], "0.00")

    def test_unpaid_credit_excluded(self):
        st = build(collected_cash=D("90000"))  # 360,000 still owing
        self.assertEqual(st["uncollected"], "360000.00")
        self.assertEqual(st["allowance_total"], "9000.00")
        self.assertEqual(st["bonus_base"], "81000.00")
        self.assertEqual(st["bonus_amount"], "2430.00")

    def test_prior_adjustment_applied_next_statement(self):
        st = build(prior_adjustment=D("-2700"))
        self.assertEqual(st["prior_adjustment"], "-2700.00")
        self.assertEqual(st["total_payable"], "54450.00")  # 57,150 - 2,700
        claw = build(packs_sold=1, collected_cash=D("9000"), target_packs=1,
                     prior_adjustment=D("-5000"))
        self.assertEqual(claw["amount_payable_now"], "0.00")
        self.assertEqual(claw["carry_forward_clawback"], "-3857.00")

    def test_scalar_collected_assumption_reported_and_float_rejected(self):
        self.assertTrue(build()["assumptions"])
        dated = build(collected_cash=[{"date": "2026-12-10",
                                       "amount": "450000"}])
        self.assertEqual(dated["assumptions"], [])
        with self.assertRaises(TypeError):
            build(collected_cash=450000.0)


try:
    import os as _os
    if not _os.environ.get("DJANGO_SETTINGS_MODULE"):
        raise RuntimeError("Django settings not configured")
    from django.test import TestCase

    class TestStatementFromRecords(TestCase):
        def test_gm_confirmed_net_payment_grossed_up(self):
            from accounts.models import User
            from sales.models import (SalesManagerPayment, SalesPerson,
                                      SalesResult)
            from api_v1.commission_api import statement_from_records

            sm = User.objects.create(username="sm1", full_name="SM One",
                                     role="sales_manager")
            gm = User.objects.create(username="gm1", full_name="GM One",
                                     role="manager")
            sp = SalesPerson.objects.create(name="Promoter", channel="promoter",
                                            created_by=sm)
            SalesResult.objects.create(
                date=date(2026, 12, 8), sales_person=sp,
                material_type="maize", qty_sold=50, qty_returned=0,
                unit_price=D("9000"), commission_pct=D("10"),
                recorded_by=sm)
            # SM remits net 405,000 (kept 45,000 allowance); GM confirms
            # inside the window. A pending payment must earn nothing.
            SalesManagerPayment.objects.create(
                date=date(2026, 12, 15), sales_manager=sm,
                amount_cash=D("405000"), recorded_by=sm, status="confirmed",
                confirmed_by=gm,
                confirmed_at=datetime(2026, 12, 15, tzinfo=timezone.utc))
            SalesManagerPayment.objects.create(
                date=date(2026, 12, 16), sales_manager=sm,
                amount_cash=D("99999"), recorded_by=sm, status="pending_gm",
                confirmed_at=datetime(2026, 12, 16, tzinfo=timezone.utc))
            st = statement_from_records(
                sm.pk, START, END, target_packs=50, allowance_pct=D("10"),
                bonus_tiers=TIERS)
            self.assertEqual(st["net_packs"], 50)
            self.assertEqual(st["collected"], "450000.00")  # grossed up
            self.assertEqual(st["allowance_total"], "45000.00")
            self.assertEqual(st["net_expected"], "405000.00")
            self.assertEqual(st["bonus_amount"], "12150.00")
            self.assertEqual(st["source_counts"]["gm_confirmed_payments"], 1)
except Exception:  # Django not configured: pure tests still run
    pass


if __name__ == "__main__":
    unittest.main()
