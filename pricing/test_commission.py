"""Runnable with: python -m pytest test_commission.py  OR  python -m unittest"""
import unittest
from datetime import date
from decimal import Decimal

from pricing.commission import (Adjustment, BonusTier, Collection, PeriodConfig,
                        ReturnLine, SaleLine, compute_statement)

D = Decimal
START, END = date(2026, 12, 7), date(2026, 12, 13)  # Mon-Sun example week


def cfg(**kw):
    base = dict(sales_manager_id=1, period_start=START, period_end=END,
                target_packs=50, allowance_pct=D("10"),
                bonus_tiers=(BonusTier(D("1.00"), D("3")),
                             BonusTier(D("1.20"), D("5"))))
    base.update(kw)
    return PeriodConfig(**base)


def sale(packs, price="9000", seller="own", on=date(2026, 12, 8)):
    return SaleLine(on, packs, D(price), seller)


def coll(amount, on=date(2026, 12, 10)):
    return Collection(on, D(amount))


class TestWorkedExample(unittest.TestCase):
    def test_answers_section14_example(self):
        st = compute_statement(
            cfg(), [sale(40), sale(20, seller="team")], [coll("450000")],
            returns=[ReturnLine(date(2026, 12, 9), 5, D("9000"))])
        self.assertEqual(st.net_packs_sold, 55)          # own + team - returns
        self.assertTrue(st.target_met)
        self.assertEqual(st.net_sold_value, D("495000.00"))
        self.assertEqual(st.allowance_earned, D("45000.00"))   # 10% of collected
        self.assertEqual(st.net_remittance_due, D("405000.00"))
        self.assertEqual(st.bonus_base_net, D("405000.00"))    # net, anti-stacking
        self.assertEqual(st.target_bonus, D("12150.00"))       # 3% of net, not gross
        self.assertEqual(st.total_payable_to_sm, D("57150.00"))
        self.assertEqual(st.uncollected, D("45000.00"))        # earns nothing

    def test_single_pack_9000(self):
        st = compute_statement(cfg(target_packs=1), [sale(1)], [coll("9000")])
        self.assertEqual(st.allowance_earned, D("900.00"))
        self.assertEqual(st.net_remittance_due, D("8100.00"))


class TestAntiStacking(unittest.TestCase):
    def test_bonus_never_on_allowance_and_tiers_never_add(self):
        # 60/50 = 120% -> 5% tier only (not 3+5=8%), on net base.
        st = compute_statement(cfg(), [sale(60)], [coll("540000")])
        self.assertEqual(st.bonus_pct_applied, D("5"))
        self.assertEqual(st.allowance_earned, D("54000.00"))
        self.assertEqual(st.target_bonus, D("24300.00"))  # 5% x 486,000
        # Every naira once: allowance + bonus + factory net = collected.
        factory_net = st.collected_total - st.total_payable_to_sm
        self.assertEqual(st.allowance_earned + st.target_bonus + factory_net,
                         st.collected_total)

    def test_fixed_and_tiered_bonus_rejected_together(self):
        with self.assertRaises(ValueError):
            cfg(fixed_bonus=D("20000"))

    def test_fixed_bonus_only_when_target_met(self):
        c = cfg(bonus_tiers=(), fixed_bonus=D("20000"))
        hit = compute_statement(c, [sale(50)], [coll("450000")])
        miss = compute_statement(c, [sale(49)], [coll("441000")])
        self.assertEqual(hit.target_bonus, D("20000.00"))
        self.assertEqual(miss.target_bonus, D("0.00"))
        self.assertEqual(miss.guide_bonus_if_target_met, D("20000.00"))


class TestTargetAndWindow(unittest.TestCase):
    def test_target_missed_allowance_still_earned(self):
        st = compute_statement(cfg(), [sale(30)], [coll("270000")])
        self.assertFalse(st.target_met)
        self.assertEqual(st.allowance_earned, D("27000.00"))
        self.assertEqual(st.target_bonus, D("0.00"))
        self.assertGreater(st.guide_bonus_if_target_met, D("0"))

    def test_team_sales_count_toward_target(self):
        st = compute_statement(cfg(), [sale(10), sale(40, seller="team")],
                               [coll("450000")])
        self.assertTrue(st.target_met)

    def test_seven_day_window_boundary(self):
        # Period ends 13 Dec; window ends 20 Dec inclusive.
        inside = compute_statement(cfg(), [sale(50)],
                                   [coll("450000", date(2026, 12, 20))])
        outside = compute_statement(cfg(), [sale(50)],
                                    [coll("450000", date(2026, 12, 21))])
        self.assertEqual(inside.window_end, date(2026, 12, 20))
        self.assertGreater(inside.target_bonus, D("0"))
        self.assertEqual(outside.target_bonus, D("0.00"))
        self.assertEqual(outside.allowance_earned, D("45000.00"))  # still earned
        self.assertEqual(outside.collected_after_window, D("450000.00"))

    def test_return_can_drop_below_target(self):
        st = compute_statement(cfg(), [sale(52)], [coll("450000")],
                               returns=[ReturnLine(date(2026, 12, 9), 3, D("9000"))])
        self.assertEqual(st.net_packs_sold, 49)
        self.assertEqual(st.target_bonus, D("0.00"))


class TestMoneyRules(unittest.TestCase):
    def test_unpaid_credit_and_bad_debt_earn_nothing(self):
        st = compute_statement(cfg(), [sale(50)], [coll("90000")])
        self.assertEqual(st.allowance_earned, D("9000.00"))
        self.assertEqual(st.uncollected, D("360000.00"))

    def test_over_collection_excluded_not_paid(self):
        st = compute_statement(cfg(), [sale(50)], [coll("500000")])
        self.assertEqual(st.collected_total, D("450000.00"))
        self.assertEqual(st.over_collected, D("50000.00"))
        self.assertEqual(st.allowance_earned, D("45000.00"))

    def test_partial_collection_pro_rata_allowance(self):
        st = compute_statement(cfg(target_packs=1), [sale(1)], [coll("4500")])
        self.assertEqual(st.allowance_earned, D("450.00"))
        self.assertEqual(st.net_remittance_due, D("4050.00"))

    def test_prior_period_correction_is_next_statement_adjustment(self):
        st = compute_statement(cfg(), [sale(50)], [coll("450000")],
                               adjustments=[Adjustment(D("-2700"),
                                                       "return after payout, wk prior")])
        self.assertEqual(st.adjustments_total, D("-2700.00"))
        self.assertEqual(st.total_payable_to_sm,
                         st.allowance_earned + st.target_bonus - D("2700"))

    def test_kobo_rounding_half_up_aggregate(self):
        st = compute_statement(cfg(target_packs=1, allowance_pct=D("10")),
                               [sale(1, price="9999.99")], [coll("9999.99")])
        self.assertEqual(st.allowance_earned, D("1000.00"))


class TestValidation(unittest.TestCase):
    def test_float_money_rejected(self):
        with self.assertRaises(TypeError):
            SaleLine(date(2026, 12, 8), 1, 9000.0)

    def test_out_of_period_sale_and_return_rejected(self):
        with self.assertRaises(ValueError):
            compute_statement(cfg(), [sale(1, on=date(2026, 12, 14))], [])
        with self.assertRaises(ValueError):
            compute_statement(cfg(), [sale(50)], [],
                              returns=[ReturnLine(date(2026, 12, 14), 1, D("9000"))])

    def test_returns_exceeding_sales_rejected(self):
        with self.assertRaises(ValueError):
            compute_statement(cfg(), [sale(2)], [],
                              returns=[ReturnLine(date(2026, 12, 9), 3, D("9000"))])

    def test_bad_config_rejected(self):
        with self.assertRaises(ValueError):
            cfg(target_packs=0)
        with self.assertRaises(ValueError):
            BonusTier(D("0.90"), D("3"))  # bonus below target not allowed


if __name__ == "__main__":
    unittest.main()
