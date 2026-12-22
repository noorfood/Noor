"""Commission statement wiring for the API layer (round-2 workstream D).

Pure aggregate builder + best-effort record-backed builder on top of
``pricing.commission`` (the verified two-part engine). No Django import at
module level, so ``build_statement`` is usable/testable without settings;
``statement_from_records`` imports models lazily.

ANTI-STACKING RULE (DECISION, same as pricing/commission.py docstring)
----------------------------------------------------------------------
The bonus base is NET collected cash after the allowance:
    bonus_base = collected_in_window_net_of_returns - allowance_on_it
The bonus is never paid on the allowance the SM already kept, and the
allowance is never paid on the bonus. 10% allowance + 3% bonus therefore
costs 12.7% of gross collected, not 13%, and for every statement
    allowance_total + bonus_amount + factory_net == collected_net_of_returns
(each naira counted once; the dict carries this as a checkable proof).
If the MD wants a bonus worth x% of *gross*, config must set
tier_pct = x / (1 - allowance_pct); nothing is silently grossed up here.

Other rules carried from the engine: allowance only on GM-confirmed
collected cash (unpaid credit/bad debt earns nothing, no time window);
bonus only if net packs (sold - returns in period) >= target, and only
on cash GM-confirmed by period_end + 7 days; returns in the period
reduce packs, sold value and (via returns_cash, the cash refunded)
collected cash, deducted from in-window collections first so a refund
shrinks the bonus base before it shrinks late cash; a correction after
payment is a signed ``prior_adjustment`` on the NEXT statement, past
statements are never rewritten. No profit/margin anywhere.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from pricing.commission import (
    COLLECTION_WINDOW_DAYS, ZERO, Adjustment, BonusTier, Collection,
    PeriodConfig, ReturnLine, SaleLine, compute_statement,
)

KOBO = Decimal("0.01")
RULE = ("bonus_base = collected in window (net of return refunds) "
        "minus allowance on it; bonus never on allowance, "
        "allowance never on bonus")


def _d(value, name):
    if isinstance(value, float) or isinstance(value, bool):
        raise TypeError(f"{name} must be Decimal/int/str, not float")
    d = Decimal(value)
    if not d.is_finite():
        raise ValueError(f"{name} must be finite")
    return d


def _q(d):
    return d.quantize(KOBO, rounding=ROUND_HALF_UP)


def _s(d):
    return str(_q(Decimal(d)))


def _as_date(value, name):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise TypeError(f"{name} must be a date or ISO date string")


def _tiers(bonus_tiers):
    out = []
    for t in bonus_tiers or ():
        if isinstance(t, BonusTier):
            out.append(t)
        elif isinstance(t, dict):
            out.append(BonusTier(_d(t["threshold_ratio"], "threshold_ratio"),
                                 _d(t["bonus_pct"], "bonus_pct")))
        else:  # (threshold_ratio, bonus_pct) pair
            ratio, pct = t
            out.append(BonusTier(_d(ratio, "threshold_ratio"),
                                 _d(pct, "bonus_pct")))
    return tuple(sorted(out, key=lambda t: t.threshold_ratio))


def _collections(collected_cash, period_start, period_end, collected_date,
                 assumptions):
    """Normalise scalar / [(date, amount)] / [{'date','amount'}] / [Collection].

    A bare scalar has no confirmation date: it is assumed GM-confirmed
    inside the window (dated period_end) unless collected_date is given.
    That assumption is reported, never hidden.
    """
    if collected_cash is None:
        return []
    if isinstance(collected_cash, (int, str, Decimal)):
        when = (_as_date(collected_date, "collected_date")
                if collected_date else period_end)
        if not collected_date:
            assumptions.append(
                "collected_cash given as a scalar with no confirmation "
                "date: assumed GM-confirmed inside the +7d window")
        amount = _d(collected_cash, "collected_cash")
        return [] if amount == 0 else [Collection(when, amount)]
    out = []
    for item in collected_cash:
        if isinstance(item, Collection):
            out.append(item)
        elif isinstance(item, dict):
            when = item.get("gm_confirmed_date") or item.get("date")
            if when is None:
                raise ValueError("collection entry needs a confirmation date")
            out.append(Collection(_as_date(when, "collection date"),
                                  _d(item["amount"], "collection amount")))
        else:
            when, amount = item
            out.append(Collection(_as_date(when, "collection date"),
                                  _d(amount, "collection amount")))
    return out


def _statement_dict(st, *, prior_adjustment, extra=None):
    factory_net = _q(st.collected_total - st.allowance_earned
                     - st.target_bonus)
    total = st.total_payable_to_sm
    out = {
        "sm_id": st.sales_manager_id,
        "period_start": st.period_start.isoformat(),
        "period_end": st.period_end.isoformat(),
        "window_end": st.window_end.isoformat(),
        "packs_sold": st.gross_packs_sold,
        "returns_packs": st.returned_packs,
        "net_packs": st.net_packs_sold,
        "target_packs": st.target_packs,
        "target_met": st.target_met,
        # Anti-double-count proof fields (all Decimal strings).
        "gross": _s(st.gross_sold_value),
        "returns_value": _s(st.returned_value),
        "net_sold_value": _s(st.net_sold_value),
        "collected_gross": _s(st.collected_total + st.over_collected),
        "collected": _s(st.collected_total),  # capped, net of refunds
        "collected_in_window": _s(st.collected_in_window),
        "collected_after_window": _s(st.collected_after_window),
        "over_collected": _s(st.over_collected),
        "uncollected": _s(st.uncollected),
        "allowance_pct": str(st.allowance_pct),
        "allowance_total": _s(st.allowance_earned),
        "allowance_payable": st.allowance_earned > 0,
        "net_expected": _s(st.net_remittance_due),  # factory remittance
        "bonus_base": _s(st.bonus_base_net),
        "bonus_pct_applied": (str(st.bonus_pct_applied)
                              if st.bonus_pct_applied is not None else None),
        "bonus_amount": _s(st.target_bonus),
        "bonus_payable": bool(st.target_met and st.target_bonus > 0),
        "guide_bonus_if_target_met": _s(st.guide_bonus_if_target_met),
        "prior_adjustment": _s(prior_adjustment),
        "total_payable": _s(total),
        "amount_payable_now": _s(max(total, ZERO)),
        "carry_forward_clawback": _s(min(total, ZERO)),
        "factory_net_from_collected": _s(factory_net),
        "anti_double_count": {
            "rule": RULE,
            "collected_net_of_returns": _s(st.collected_total),
            "allowance_total": _s(st.allowance_earned),
            "bonus_base": _s(st.bonus_base_net),
            "bonus_amount": _s(st.target_bonus),
            "factory_net_from_collected": _s(factory_net),
            "allowance_plus_bonus_plus_factory_net_equals_collected": (
                st.allowance_earned + st.target_bonus + factory_net
                == st.collected_total),
        },
        "notes": list(st.notes),
    }
    if extra:
        out.update(extra)
    return out


def build_statement(sm_id, period_start, period_end, packs_sold,
                    collected_cash, target_packs, allowance_pct,
                    bonus_tiers=(), fixed_bonus=None, returns_packs=0,
                    returns_cash=ZERO, prior_adjustment=ZERO,
                    pack_price=None, collected_date=None,
                    collection_window_days=COLLECTION_WINDOW_DAYS):
    """Aggregate statement -> breakdown dict (money as Decimal strings).

    ``collected_cash`` is GROSS customer cash GM-confirmed for packs sold
    in the period (scalar, or dated entries for the 7-day window test).
    ``pack_price`` prices packs_sold/returns; if omitted, gross sold
    value is assumed equal to collected + returns_cash (fully collected)
    and that assumption is reported. ``returns_cash`` is cash refunded
    for in-period returns; it reduces collected cash (in-window first).
    ``prior_adjustment`` is the signed correction for a previous paid
    period, applied here and never by rewriting that statement.
    """
    period_start = _as_date(period_start, "period_start")
    period_end = _as_date(period_end, "period_end")
    packs_sold, returns_packs = int(packs_sold), int(returns_packs)
    returns_cash = _d(returns_cash, "returns_cash")
    prior_adjustment = _d(prior_adjustment, "prior_adjustment")
    if packs_sold < 0 or returns_packs < 0 or returns_cash < 0:
        raise ValueError("packs/returns cannot be negative")
    if returns_packs > packs_sold:
        raise ValueError("returns_packs exceeds packs_sold in period")

    assumptions = []
    collections = _collections(collected_cash, period_start, period_end,
                               collected_date, assumptions)
    collected_total_raw = sum((c.amount for c in collections), ZERO)
    if returns_cash > collected_total_raw:
        raise ValueError(
            "returns_cash exceeds collected_cash: a refund bigger than "
            "this period's collections belongs in prior_adjustment")

    if pack_price is None:
        if packs_sold == 0:
            price = Decimal("1")  # no sale line is built below
        else:
            price = (collected_total_raw + returns_cash) / packs_sold
            assumptions.append(
                "pack_price not given: gross sold value assumed equal to "
                "collected_cash + returns_cash (fully collected)")
            if price <= 0:
                raise ValueError(
                    "pack_price required when nothing was collected")
    else:
        price = _d(pack_price, "pack_price")
        if price <= 0:
            raise ValueError("pack_price must be positive")

    # Refund reduces collected cash, in-window collections first.
    window_end = period_end + timedelta(days=collection_window_days)
    refund_left = returns_cash
    net_collections = []
    for c in sorted(collections,
                    key=lambda c: c.gm_confirmed_date > window_end):
        cut = min(c.amount, refund_left)
        refund_left -= cut
        if c.amount - cut > 0:
            net_collections.append(Collection(c.gm_confirmed_date,
                                              c.amount - cut))

    config = PeriodConfig(
        sales_manager_id=int(sm_id), period_start=period_start,
        period_end=period_end, target_packs=int(target_packs),
        allowance_pct=_d(allowance_pct, "allowance_pct"),
        bonus_tiers=_tiers(bonus_tiers),
        fixed_bonus=(_d(fixed_bonus, "fixed_bonus")
                     if fixed_bonus is not None else None),
        collection_window_days=int(collection_window_days))
    sales = [SaleLine(period_start, packs_sold, price)] if packs_sold else []
    returns = ([ReturnLine(period_start, returns_packs, price)]
               if returns_packs else [])
    adjustments = ([Adjustment(prior_adjustment, "prior period correction")]
                   if prior_adjustment != 0 else [])
    st = compute_statement(config, sales, net_collections, returns,
                           adjustments)
    return _statement_dict(st, prior_adjustment=prior_adjustment, extra={
        "collected_gross": _s(collected_total_raw),  # before refund/cap
        "returns_cash": _s(returns_cash),
        "assumptions": assumptions,
    })


def statement_from_records(sm_id, period_start, period_end, target_packs,
                           allowance_pct, bonus_tiers=(), fixed_bonus=None,
                           prior_adjustment=ZERO, payments_are_net=True,
                           collections_until=None):
    """Best-effort statement from live sales models.

    Packs/returns: ``sales.SalesResult`` rows recorded_by the SM with
    date in period and is_corrected=False (qty_sold/qty_returned at the
    stamped unit_price; whole sacks from 1kg pieces, qty_pieces//10,
    remainder pieces excluded and warned about).
    Collections: ``sales.SalesManagerPayment`` rows for the SM with
    status='confirmed' (GM-confirmed; pending/rejected earn nothing),
    attributed by confirmed_at date in [period_start, collections_until
    or period_end+7d]. LIMITATION: payments carry no link to a sale or
    period, so attribution is by confirmation date only and a payment
    confirmed in the +7d tail also falls inside the next period's range
    -- callers must not double-submit overlapping periods (the engine's
    cap at net sold value bounds, but does not eliminate, the risk).
    Amounts are treated as NET remittance (what the SM sent the factory
    after keeping allowance) and grossed up by 1/(1-allowance_pct);
    pass payments_are_net=False if the stored amounts are gross.
    """
    from sales.models import SalesManagerPayment, SalesResult

    period_start = _as_date(period_start, "period_start")
    period_end = _as_date(period_end, "period_end")
    allowance_pct = _d(allowance_pct, "allowance_pct")
    prior_adjustment = _d(prior_adjustment, "prior_adjustment")
    window_end = period_end + timedelta(days=COLLECTION_WINDOW_DAYS)
    until = (_as_date(collections_until, "collections_until")
             if collections_until else window_end)
    warnings = []

    sales, returns = [], []
    results = SalesResult.objects.filter(
        recorded_by_id=sm_id, is_corrected=False,
        date__gte=period_start, date__lte=period_end)
    for r in results:
        packs = r.qty_sold + r.qty_pieces_sold // 10
        if r.qty_pieces_sold % 10:
            warnings.append(
                f"SalesResult {r.pk}: {r.qty_pieces_sold % 10} loose 1kg "
                "pieces excluded from pack count/value")
        if packs:
            sales.append(SaleLine(r.date, packs, r.unit_price))
        ret = r.qty_returned + r.qty_pieces_returned // 10
        if ret:
            returns.append(ReturnLine(r.date, ret, r.unit_price))

    if payments_are_net and allowance_pct >= 100:
        raise ValueError("cannot gross up net payments at 100% allowance")
    gross_factor = (Decimal(1) / (1 - allowance_pct / 100)
                    if payments_are_net else Decimal(1))
    collections, excluded = [], 0
    payments = SalesManagerPayment.objects.filter(
        sales_manager_id=sm_id,
        confirmed_at__date__gte=period_start,
        confirmed_at__date__lte=until)
    for p in payments:
        if p.status != "confirmed":
            excluded += 1
            continue
        amount = _q((p.amount_cash + p.amount_transfer) * gross_factor)
        if amount > 0:
            collections.append(Collection(p.confirmed_at.date(), amount))
    if excluded:
        warnings.append(
            f"{excluded} payment(s) in range not GM-confirmed: excluded, "
            "earn nothing until confirmed")
    if payments_are_net:
        warnings.append(
            "SalesManagerPayment amounts treated as net remittance and "
            "grossed up by 1/(1-allowance_pct)")

    config = PeriodConfig(
        sales_manager_id=int(sm_id), period_start=period_start,
        period_end=period_end, target_packs=int(target_packs),
        allowance_pct=allowance_pct, bonus_tiers=_tiers(bonus_tiers),
        fixed_bonus=(_d(fixed_bonus, "fixed_bonus")
                     if fixed_bonus is not None else None))
    adjustments = ([Adjustment(prior_adjustment, "prior period correction")]
                   if prior_adjustment != 0 else [])
    st = compute_statement(config, sales, collections, returns, adjustments)
    return _statement_dict(st, prior_adjustment=prior_adjustment, extra={
        "returns_cash": "0.00",  # refunds not stored; engine cap applies
        "assumptions": [],
        "warnings": warnings,
        "source_counts": {
            "sales_result_rows": len(sales),
            "return_rows": len(returns),
            "gm_confirmed_payments": len(collections),
            "collections_until": until.isoformat(),
        },
    })
