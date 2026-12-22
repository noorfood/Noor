"""Noor Foods two-part sales-manager commission — pure logic, no Django/DB.

Authority: Phase 0 answers section 14 (supersedes brief 5.12's single
"commission only when target reached" percentage) and section 8 (returns).

THE TWO PARTS, AND WHY THEY CANNOT DOUBLE-COUNT
------------------------------------------------
Part 1 — per-pack allowance (team pool, SM is sole counterparty):
    The MD sets one percentage, e.g. 10%. On a NGN 9,000 pack the SM's
    allowance is NGN 900 and the factory expects NGN 8,100 net remittance.
    The factory never pays team members; how the SM splits the pool is
    private and is NOT modelled here.
    Allowance is *earned* only on cash actually collected and confirmed
    by the GM:  allowance = pct x min(GM-confirmed collected, net sold value).
    Unpaid credit / bad debt therefore earns nothing until collected.
    Allowance has NO 7-day window: late cash still carries its allowance,
    because net remittance (collected - allowance) is owed whenever the
    cash arrives.

Part 2 — target bonus (additional, only if the pack target is met):
    Target counts net packs sold in the period by the SM *and* his team
    (returns recorded in the period subtract). If net packs >= target,
    bonus = tier_pct x bonus_base, OR an MD-set fixed cash amount
    (exactly one of the two; never both).
    ANTI-STACKING RULE: bonus_base is NET factory cash, i.e.
        bonus_base = (collected within window, capped) - allowance on it
    The bonus is never calculated on the allowance the SM already kept,
    and the allowance is never calculated on the bonus. So 10% allowance
    + 3% bonus is 12.7% of gross collected, not 13%, and the factory's
    net from gross collected G is G - allowance - bonus, each naira
    counted once. If the MD wants a bonus worth x% of *gross*, set
    tier_pct = x / (1 - allowance_pct) explicitly in config; the engine
    will not silently gross-up.
    COLLECTION WINDOW: only cash GM-confirmed on or before
    period_end + 7 days counts toward the bonus. Cash confirmed later
    earns allowance only and does not reopen a closed statement.

RETURNS / BAD DEBT / CORRECTIONS
--------------------------------
- Return recorded inside the period: subtracts packs and value
  (original stamped/sale price, answers 8.1-8.2) before every test.
- Return/correction landing after the statement was paid: pass it as a
  signed ``Adjustment`` on the NEXT statement. Past statements are never
  rewritten (answers 14.3); this module only computes, callers persist.
- Bad debt write-off: removes receivable, earns nothing, does not
  change packs sold (the packs were sold); model it by simply never
  supplying a collection. A later recovery is a normal collection.
- Over-collection above net sold value is excluded from both parts and
  reported as ``over_collected`` (unmatched money, needs review) —
  never paid out as commission.

All money is Decimal, quantised to kobo (0.01, ROUND_HALF_UP) once per
component on the aggregate (not per pack, so no rounding drift).
Floats are rejected: pass Decimal or int/str via the dataclasses.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

KOBO = Decimal("0.01")
ZERO = Decimal("0.00")
COLLECTION_WINDOW_DAYS = 7


def _money(value, name: str) -> Decimal:
    if isinstance(value, float) or isinstance(value, bool):
        raise TypeError(f"{name} must be Decimal/int/str, not float")
    try:
        d = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not a valid amount: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{name} must be finite")
    return d


def _q(d: Decimal) -> Decimal:
    return d.quantize(KOBO, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class BonusTier:
    """At >= threshold_ratio x target packs, bonus_pct applies.

    Example: BonusTier(Decimal('1.00'), Decimal('3'))  -> 3% at target
             BonusTier(Decimal('1.20'), Decimal('5'))  -> 5% at 120%
    The highest tier whose threshold is met wins; tiers never add up.
    """
    threshold_ratio: Decimal
    bonus_pct: Decimal

    def __post_init__(self):
        object.__setattr__(self, "threshold_ratio", _money(self.threshold_ratio, "threshold_ratio"))
        object.__setattr__(self, "bonus_pct", _money(self.bonus_pct, "bonus_pct"))
        if self.threshold_ratio < 1:
            raise ValueError("bonus tier threshold must be >= 1.00 (target met)")
        if not (ZERO <= self.bonus_pct <= Decimal("100")):
            raise ValueError("bonus_pct must be between 0 and 100")


@dataclass(frozen=True)
class PeriodConfig:
    sales_manager_id: int
    period_start: date
    period_end: date
    target_packs: int
    allowance_pct: Decimal                 # e.g. Decimal('10') = 10%
    bonus_tiers: tuple = ()                # tuple[BonusTier, ...]
    fixed_bonus: Decimal | None = None     # XOR bonus_tiers
    collection_window_days: int = COLLECTION_WINDOW_DAYS

    def __post_init__(self):
        object.__setattr__(self, "allowance_pct", _money(self.allowance_pct, "allowance_pct"))
        if self.fixed_bonus is not None:
            object.__setattr__(self, "fixed_bonus", _money(self.fixed_bonus, "fixed_bonus"))
        if self.period_end < self.period_start:
            raise ValueError("period_end before period_start")
        if self.target_packs <= 0:
            raise ValueError("target_packs must be positive")
        if not (ZERO <= self.allowance_pct <= Decimal("100")):
            raise ValueError("allowance_pct must be between 0 and 100")
        if self.bonus_tiers and self.fixed_bonus is not None:
            raise ValueError("set bonus_tiers OR fixed_bonus, never both (anti-stacking)")
        if self.fixed_bonus is not None and self.fixed_bonus < 0:
            raise ValueError("fixed_bonus cannot be negative")
        ratios = [t.threshold_ratio for t in self.bonus_tiers]
        if ratios != sorted(ratios) or len(set(ratios)) != len(ratios):
            raise ValueError("bonus_tiers must be sorted by unique threshold_ratio")
        if self.collection_window_days < 0:
            raise ValueError("collection_window_days cannot be negative")

    @property
    def window_end(self) -> date:
        return self.period_end + timedelta(days=self.collection_window_days)


@dataclass(frozen=True)
class SaleLine:
    """Packs sold in the period at the stamped MD price. seller: own|team."""
    sale_date: date
    packs: int
    unit_price: Decimal
    seller: str = "own"

    def __post_init__(self):
        object.__setattr__(self, "unit_price", _money(self.unit_price, "unit_price"))
        if self.packs <= 0 or self.unit_price <= 0:
            raise ValueError("sale packs and unit_price must be positive")
        if self.seller not in ("own", "team"):
            raise ValueError("seller must be 'own' or 'team'")

    @property
    def value(self) -> Decimal:
        return _q(self.unit_price * self.packs)


@dataclass(frozen=True)
class Collection:
    """Gross customer cash for period packs, GM-confirmed on this date.

    ``amount`` is gross (before allowance retention). If the caller only
    knows net remittance received, gross it up BEFORE calling:
    gross = net / (1 - allowance_pct/100); do not pass net as gross or
    the allowance would be taken twice.
    """
    gm_confirmed_date: date
    amount: Decimal

    def __post_init__(self):
        object.__setattr__(self, "amount", _money(self.amount, "amount"))
        if self.amount <= 0:
            raise ValueError("collection amount must be positive")


@dataclass(frozen=True)
class ReturnLine:
    """Return credited at original stamped/sale price (answers 8)."""
    return_date: date
    packs: int
    unit_price: Decimal

    def __post_init__(self):
        object.__setattr__(self, "unit_price", _money(self.unit_price, "unit_price"))
        if self.packs <= 0 or self.unit_price <= 0:
            raise ValueError("return packs and unit_price must be positive")

    @property
    def value(self) -> Decimal:
        return _q(self.unit_price * self.packs)


@dataclass(frozen=True)
class Adjustment:
    """Signed correction to a PREVIOUS paid period, applied to this
    statement (answers 14.3). Negative = clawback. Never edits history."""
    amount: Decimal
    reason: str

    def __post_init__(self):
        object.__setattr__(self, "amount", _money(self.amount, "amount"))
        if not self.reason.strip():
            raise ValueError("adjustment needs a reason")


@dataclass(frozen=True)
class Statement:
    sales_manager_id: int
    period_start: date
    period_end: date
    window_end: date
    gross_packs_sold: int
    returned_packs: int
    net_packs_sold: int
    target_packs: int
    target_met: bool
    gross_sold_value: Decimal
    returned_value: Decimal
    net_sold_value: Decimal
    collected_total: Decimal          # GM-confirmed, capped at net value
    collected_in_window: Decimal      # capped subset inside +7d window
    collected_after_window: Decimal
    over_collected: Decimal           # excluded, unmatched/needs review
    uncollected: Decimal              # credit/bad-debt: earns nothing
    allowance_pct: Decimal
    allowance_earned: Decimal         # part 1
    net_remittance_due: Decimal       # collected_total - allowance
    bonus_pct_applied: Decimal | None
    bonus_base_net: Decimal           # collected_in_window - its allowance
    target_bonus: Decimal             # part 2 (0 if target missed)
    adjustments_total: Decimal
    total_payable_to_sm: Decimal      # allowance + bonus + adjustments
    guide_bonus_if_target_met: Decimal  # live guide line (answers 14.5)
    notes: tuple = field(default_factory=tuple)


def _bonus_for(config: PeriodConfig, net_packs: int, bonus_base_net: Decimal):
    """(pct_or_None, amount). Highest met tier only; tiers never stack."""
    if net_packs < config.target_packs:
        return None, ZERO
    if config.fixed_bonus is not None:
        return None, _q(config.fixed_bonus)
    ratio = Decimal(net_packs) / Decimal(config.target_packs)
    chosen = None
    for tier in config.bonus_tiers:
        if ratio >= tier.threshold_ratio:
            chosen = tier
    if chosen is None:
        return None, ZERO
    return chosen.bonus_pct, _q(bonus_base_net * chosen.bonus_pct / Decimal("100"))


def compute_statement(config: PeriodConfig, sales, collections,
                      returns=(), adjustments=()) -> Statement:
    """Compute one SM period statement. Pure: same inputs, same output.

    Sales/returns outside [period_start, period_end] are rejected (they
    belong to another period) rather than silently dropped. Collections
    may be confirmed after period_end (window rule decides bonus use);
    a collection confirmed before period_start is rejected as misfiled.
    """
    sales, collections = list(sales), list(collections)
    returns, adjustments = list(returns), list(adjustments)
    for s in sales:
        if not (config.period_start <= s.sale_date <= config.period_end):
            raise ValueError(f"sale {s.sale_date} outside period")
    for r in returns:
        if not (config.period_start <= r.return_date <= config.period_end):
            raise ValueError(
                f"return {r.return_date} outside period; if it reverses a "
                "paid period, pass it as an Adjustment on this statement")
    for c in collections:
        if c.gm_confirmed_date < config.period_start:
            raise ValueError(f"collection {c.gm_confirmed_date} before period")

    gross_packs = sum(s.packs for s in sales)
    returned_packs = sum(r.packs for r in returns)
    net_packs = gross_packs - returned_packs
    if net_packs < 0:
        raise ValueError("returns exceed packs sold in period")
    gross_value = sum((s.value for s in sales), ZERO)
    returned_value = sum((r.value for r in returns), ZERO)
    net_value = gross_value - returned_value
    if net_value < 0:
        raise ValueError("returned value exceeds sold value in period")

    raw_total = sum((c.amount for c in collections), ZERO)
    raw_window = sum((c.amount for c in collections
                      if c.gm_confirmed_date <= config.window_end), ZERO)
    # Cap at net sold value: excess is unmatched money, never commission.
    collected_total = min(raw_total, net_value)
    collected_window = min(raw_window, net_value)
    over = _q(raw_total - collected_total)
    after_window = _q(collected_total - collected_window)
    uncollected = _q(net_value - collected_total)

    pct = config.allowance_pct / Decimal("100")
    allowance = _q(collected_total * pct)
    allowance_window = _q(collected_window * pct)
    bonus_base_net = _q(collected_window - allowance_window)
    bonus_pct, bonus = _bonus_for(config, net_packs, bonus_base_net)
    # Guide line: what the bonus would be at today's collected-in-window
    # if the target were reached (lowest tier / fixed), for live display.
    if config.fixed_bonus is not None:
        guide = _q(config.fixed_bonus)
    elif config.bonus_tiers:
        guide = _q(bonus_base_net * config.bonus_tiers[0].bonus_pct / Decimal("100"))
    else:
        guide = ZERO

    adj_total = _q(sum((a.amount for a in adjustments), ZERO))
    notes = []
    if over > 0:
        notes.append("over_collected excluded: unmatched money, Needs review")
    if after_window > 0:
        notes.append("cash confirmed after +7d window: allowance only, no bonus")
    if uncollected > 0:
        notes.append("uncollected credit earns no allowance/bonus until collected")
    if net_packs < config.target_packs:
        notes.append("target not met: allowance only, no target bonus")

    return Statement(
        sales_manager_id=config.sales_manager_id,
        period_start=config.period_start, period_end=config.period_end,
        window_end=config.window_end,
        gross_packs_sold=gross_packs, returned_packs=returned_packs,
        net_packs_sold=net_packs, target_packs=config.target_packs,
        target_met=net_packs >= config.target_packs,
        gross_sold_value=_q(gross_value), returned_value=_q(returned_value),
        net_sold_value=_q(net_value),
        collected_total=_q(collected_total),
        collected_in_window=_q(collected_window),
        collected_after_window=after_window, over_collected=over,
        uncollected=uncollected, allowance_pct=config.allowance_pct,
        allowance_earned=allowance,
        net_remittance_due=_q(collected_total - allowance),
        bonus_pct_applied=bonus_pct, bonus_base_net=bonus_base_net,
        target_bonus=bonus, adjustments_total=adj_total,
        total_payable_to_sm=_q(allowance + bonus + adj_total),
        guide_bonus_if_target_met=guide, notes=tuple(notes),
    )


# Worked example (also asserted in test_commission.py):
#   Target 50 packs/week, allowance 10%, tiers 3%@100%, 5%@120%.
#   Sold 60 packs @ NGN 9,000 (40 own + 20 team) = NGN 540,000.
#   Returned 5 in period -> net 55 packs, net value NGN 495,000.
#   GM-confirmed collected NGN 450,000 inside window; NGN 45,000 credit
#   still owing (earns nothing).
#   Allowance = 10% x 450,000 = NGN 45,000. Net remittance = NGN 405,000.
#   Ratio 55/50 = 110% -> 3% tier. Bonus base = 450,000 - 45,000 = 405,000.
#   Bonus = 3% x 405,000 = NGN 12,150 (NOT 3% x 450,000 = 13,500).
#   Total payable to SM = 45,000 + 12,150 = NGN 57,150.
#   Factory net from the 450,000 collected = 450,000 - 57,150 = 392,850,
#   plus 45,000 still owing (of which 4,500 allowance only when paid).
