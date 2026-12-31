"""Sarah changes 2026-12-30: warehouse owed/payments, MD costs +
financial performance, monthly records, act-as attribution helpers.

Server is authoritative. Figures here are computed from records only;
unknown (unpriced) is None, never an invented zero.
"""
import calendar
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db.models import Sum
from django.utils import timezone

D0 = Decimal("0")


def _m(label):
    try:
        return apps.get_model(label)
    except Exception:
        return None


def dec(value, default=None):
    try:
        if value is None or value == "":
            return default
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default


def s(value):
    """Decimal -> string, None stays None (unknown, not zero)."""
    if value is None:
        return None
    return format(Decimal(value).normalize(), "f") \
        if Decimal(value) == Decimal(value).to_integral_value() \
        else str(Decimal(value).quantize(Decimal("0.01")))


def money_s(value):
    if value is None:
        return None
    return str(Decimal(value).quantize(Decimal("0.01")))


# ------------------------------------------------------------------ month
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def parse_month(raw):
    """'YYYY-MM' -> (start_date, end_date, 'YYYY-MM') or None."""
    if not raw:
        return None
    m = _MONTH_RE.match(str(raw).strip())
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 2000 <= year <= 2100):
        return None
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    return start, end, f"{year:04d}-{month:02d}"


def current_month(today=None):
    today = today or timezone.localdate()
    return f"{today.year:04d}-{today.month:02d}"


def month_of(d):
    if d is None:
        return None
    if hasattr(d, "date"):
        d = d.date()
    return f"{d.year:04d}-{d.month:02d}"


def shift_month(month, delta):
    start, _end, _key = parse_month(month)
    y = start.year + (start.month - 1 + delta) // 12
    mo = (start.month - 1 + delta) % 12 + 1
    return f"{y:04d}-{mo:02d}"


def month_options(today=None, back=24):
    """Selectable months: current + past months with any summary or
    simply the last `back` months (past months remain available)."""
    cur = current_month(today)
    return [shift_month(cur, -i) for i in range(back + 1)]


# -------------------------------------------------------------- warehouse
def warehouse_key(name):
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


def warehouse_price(material, on=None):
    """Current MD warehouse price per 10kg pack, or None if unset.
    Never falls back to the Sales Manager/company price."""
    PriceConfig = _m("pricing.PriceConfig")
    if PriceConfig is None:
        return None
    return PriceConfig.get_active_price(
        "warehouse", material, "10kg", on or timezone.localdate())


def warehouse_prices(on=None):
    out = {}
    for mat in ("maize", "wheat"):
        price = warehouse_price(mat, on)
        out[mat] = {"material": mat, "price_per_10kg_pack": money_s(price),
                    "price_set": price is not None}
    return out


def snapshot_delivery_price(delivery):
    """Freeze the warehouse price on a delivery when goods go out.
    Called at creation; later price changes never touch it."""
    if getattr(delivery, "unit_price", None) is not None:
        return delivery.unit_price
    price = warehouse_price(delivery.material_type,
                            getattr(delivery, "date", None))
    delivery.unit_price = price
    delivery.price_set_at = timezone.now() if price is not None else None
    return price


def _delivery_owed(delivery):
    """(packs_received, amount_owed or None if unpriced)."""
    received = int(getattr(delivery, "received_quantity", 0) or 0)
    if delivery.status in ("accepted", "partial",
                           "closed_with_shortage",
                           "shortage_waiting_md") and received == 0 \
            and delivery.status == "accepted":
        received = int(delivery.quantity or 0)
    price = getattr(delivery, "unit_price", None)
    if price is None:
        return received, None
    # Snapshot is per 10kg pack; scale for a 1kg delivery.
    size = dec(str(delivery.product_size).replace("kg", ""), Decimal("10"))
    per_pack = Decimal(price) * (size / Decimal("10"))
    return received, (per_pack * received).quantize(Decimal("0.01"))


def warehouse_accounts(month=None):
    """One account per warehouse (typed name): goods given out,
    amount owed at snapshot prices, paid, outstanding. Optional
    month scopes deliveries/payments to that month; outstanding is
    always all-time unless month given (then month activity plus
    opening outstanding carried from before the month)."""
    Delivery = _m("finished_store.WarehouseDelivery")
    Payment = _m("api_v1.WarehousePayment")
    accounts = {}
    if Delivery is None:
        return []
    bounds = parse_month(month) if month else None

    def acct(name, state=""):
        key = warehouse_key(name)
        if key not in accounts:
            accounts[key] = {
                "warehouse_name": name, "warehouse_key": key,
                "state": state or "",
                "packs_sent": 0, "packs_received": 0,
                "packs_pending": 0,
                "by_material": {m: {"packs_sent": 0, "packs_received": 0,
                                    "amount_owed": D0, "unpriced_packs": 0}
                                for m in ("maize", "wheat")},
                "_owed": D0, "_paid": D0, "_opening_owed": D0,
                "unpriced_packs": 0, "deliveries": 0,
                "last_delivery_date": None,
            }
        if state and not accounts[key]["state"]:
            accounts[key]["state"] = state
        return accounts[key]

    for d in Delivery.objects.all().order_by("date", "id"):
        name = d.display_warehouse_name or "Warehouse"
        a = acct(name, getattr(d, "state", ""))
        received, owed = _delivery_owed(d)
        in_month = True
        before = False
        if bounds:
            in_month = bounds[0] <= d.date <= bounds[1]
            before = d.date < bounds[0]
        if before:
            if owed is not None:
                a["_opening_owed"] += owed
            continue
        if not in_month:
            continue
        a["deliveries"] += 1
        a["packs_sent"] += int(d.quantity or 0)
        a["packs_received"] += received
        if d.status in ("pending", "partial"):
            a["packs_pending"] += max(
                0, int(d.quantity or 0) - received)
        mat = d.material_type if d.material_type in ("maize", "wheat") \
            else "maize"
        bm = a["by_material"][mat]
        bm["packs_sent"] += int(d.quantity or 0)
        bm["packs_received"] += received
        if owed is None:
            if received:
                a["unpriced_packs"] += received
                bm["unpriced_packs"] += received
        else:
            a["_owed"] += owed
            bm["amount_owed"] += owed
        if a["last_delivery_date"] is None or \
                d.date.isoformat() > a["last_delivery_date"]:
            a["last_delivery_date"] = d.date.isoformat()

    if Payment is not None:
        for p in Payment.objects.all().order_by("date", "id"):
            a = acct(p.warehouse_name)
            if bounds:
                if p.date < bounds[0]:
                    a["_opening_owed"] -= p.amount
                    continue
                if p.date > bounds[1]:
                    continue
            a["_paid"] += p.amount

    out = []
    for a in accounts.values():
        owed_total = a["_opening_owed"] + a["_owed"]
        outstanding = owed_total - a["_paid"]
        if outstanding < 0:
            outstanding = D0  # payments are capped; legacy safety
        row = {k: v for k, v in a.items() if not k.startswith("_")}
        row["by_material"] = {
            m: {**v, "amount_owed": money_s(v["amount_owed"])}
            for m, v in a["by_material"].items()}
        row.update({
            "amount_owed": money_s(a["_owed"]),
            "opening_outstanding": money_s(max(a["_opening_owed"], D0)),
            "amount_paid": money_s(a["_paid"]),
            "outstanding": money_s(outstanding),
            "fully_paid": outstanding == 0 and a["unpriced_packs"] == 0,
            "price_unknown": a["unpriced_packs"] > 0,
        })
        out.append(row)
    out.sort(key=lambda r: (-(dec(r["outstanding"], D0)),
                            r["warehouse_name"].lower()))
    return out


def warehouse_account(name, month=None):
    key = warehouse_key(name)
    for row in warehouse_accounts(month=month):
        if row["warehouse_key"] == key:
            return row
    return None


# ------------------------------------------------------------------ costs
def cost_rates(on=None):
    """MD cost rates in force. No staff cost exists. Cleaner is ONE
    rate per raw bag (not maize/wheat). Raw material cost per bag is
    maize/wheat separate. Empty sack cost is per pack sold."""
    on = on or timezone.localdate()
    Packaging = _m("pricing.PackagingCostConfig")
    pack = Packaging.get_active_config(on) if Packaging else None
    from .contract_b import current_bill_rate, current_labour_rate
    labour, cleaner = current_labour_rate(on)
    bill = current_bill_rate(on)
    raw = {m: money_s(_raw_cost_per_bag(m, on)) for m in ("maize", "wheat")}
    raw_source = {m: _raw_cost_source(m, on) for m in ("maize", "wheat")}
    sack = money_s(pack.cost_per_sack) if pack else None
    return {
        "packaging_cost_per_pack": sack,
        "empty_sack_cost_per_pack": sack,
        "empty_sack_cost": sack,
        "cost_per_sack": sack,
        "nylon_cost_per_piece": money_s(pack.nylon_cost_per_piece) if pack else None,
        "cleaner_per_bag": money_s(cleaner),
        "cleaner_cost_per_bag": money_s(cleaner),
        "cleaning_cost_per_bag": money_s(cleaner),
        "labour_cost_per_bag": money_s(labour),
        "labour_per_bag": money_s(labour),
        "bill_cost_per_bag": money_s(bill),
        "bill_per_bag": money_s(bill),
        "electricity_cost_per_bag": money_s(bill),
        "electricity_per_bag": money_s(bill),
        "raw_material_cost_per_bag": raw,
        "raw_cost_per_bag": raw,
        "raw_cost_source": raw_source,
        "effective_on": on.isoformat(),
    }


_COST_CATEGORY_WORDS = ("labour", "labor", "cleaning", "cleaner",
                        "electricity", "electric bill", "bill cost",
                        "staff cost", "staff wages", "salaries", "salary",
                        "packaging", "nylon", "sacks", "empty sack")


def _is_cost_category(expense):
    text = f"{expense.category} {expense.description}".lower()
    return any(w in text for w in _COST_CATEGORY_WORDS)


PACKS_PER_BAG = Decimal("8.3")  # 1 raw bag = 83kg flour = 8.3 x 10kg


def _weighted_procurement_cost(material, as_of):
    """Weighted actual price per bag from MD-priced procurements of
    this material received on/before `as_of`: sum of each
    procurement total / sum of bags. Only the MD can set a
    procurement price, so a priced receipt is an actual price.
    Later procurements never change an earlier sale date, and a
    closed month keeps its stored snapshot (2026-12-30d)."""
    Raw = _m("procurement.RawMaterialReceipt")
    if Raw is None:
        return None
    total_cost = D0
    total_bags = D0
    for r in Raw.objects.filter(material_type=material,
                                date__lte=as_of,
                                cost_per_bag__isnull=False):
        bags = Decimal(r.num_bags or 0)
        if bags <= 0:
            continue
        total_bags += bags
        total_cost += (Decimal(r.total_cost) if r.total_cost is not None
                       else Decimal(r.cost_per_bag) * bags)
    if total_bags > 0:
        return (total_cost / total_bags).quantize(Decimal("0.01"))
    return None


def _raw_cost_source(material, as_of):
    if _weighted_procurement_cost(material, as_of) is not None:
        return "weighted_procurement"
    Config = _m("api_v1.RawMaterialCost")
    if Config is not None and Config.objects.filter(
            material=material, effective_from__lte=as_of).exists():
        return "control_fallback"
    return None


def _raw_cost_per_bag(material, as_of):
    """Raw cost per bag for Financial Performance (2026-12-30d):
    weighted actual procurement prices first (each procurement is
    priced by the MD in Decisions; prices differ per procurement).
    The single Control raw cost is ONLY a fallback for when no
    procurement of this material has been priced yet, so profit is
    not blank before the first priced delivery. None if neither."""
    weighted = _weighted_procurement_cost(material, as_of)
    if weighted is not None:
        return weighted
    Config = _m("api_v1.RawMaterialCost")
    if Config is not None:
        row = Config.objects.filter(
            material=material, effective_from__lte=as_of).first()
        if row is not None:
            return row.cost_per_bag
    return None


def _bonus_for_period(start, end, gross_sales_revenue):
    """Target bonus: none | percentage of gross sales revenue in the
    target period | fixed. Paid rewards are not counted twice."""
    Target = _m("pricing.SalesTarget")
    if Target is None:
        return D0, []
    total = D0
    refs = []
    for t in Target.objects.all():
        t_start, t_end = t.period_bounds()
        if t_end < start or t_start > end:
            continue
        kind = getattr(t, "bonus_kind", "none") or "none"
        if kind == "none" and not (t.reward_amount or D0):
            continue
        # Hit check uses real packs sold (own + team) in its period.
        try:
            hit = bool(t.target_qty) and t.actual_qty >= t.target_qty
        except Exception:
            hit = False
        if t.target_amount:
            # Amount target: gross revenue in target period.
            rev = _gross_sales_revenue(t_start, t_end,
                                       t.sales_manager_id)
            hit = hit or rev >= t.target_amount
        paid_in_period = (
            t.reward_status == "paid" and t.reward_paid_at
            and start <= t.reward_paid_at.date() <= end)
        if paid_in_period:
            total += Decimal(t.reward_amount or D0)
            refs.append(t.pk)
            continue
        if not hit:
            continue
        if kind == "percentage" and t.bonus_percent:
            rev = _gross_sales_revenue(t_start, t_end, t.sales_manager_id)
            total += (rev * Decimal(t.bonus_percent) / Decimal("100")
                      ).quantize(Decimal("0.01"))
            refs.append(t.pk)
        elif kind == "fixed" and t.reward_amount:
            total += Decimal(t.reward_amount)
            refs.append(t.pk)
        elif kind == "none" and t.reward_amount:
            total += Decimal(t.reward_amount)  # legacy fixed bonus
            refs.append(t.pk)
    return total, refs


def _gross_sales_revenue(start, end, sm_id=None):
    """Gross pack-sales revenue on the one basis: reported + team
    not corrected, plus (factory-wide only) direct completed/
    confirmed + warehouse results. Bran is not pack sales."""
    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    total = D0
    if Reported is not None:
        qs = Reported.objects.filter(date__gte=start, date__lte=end)
        if sm_id:
            qs = qs.filter(recorded_by_id=sm_id)
        total += qs.aggregate(t=Sum("total"))["t"] or D0
    if Team is not None:
        qs = Team.objects.filter(date__gte=start, date__lte=end,
                                 is_corrected=False)
        if sm_id:
            qs = qs.filter(recorded_by_id=sm_id)
        total += qs.aggregate(t=Sum("gross_value"))["t"] or D0
    if not sm_id:
        Direct = _m("sales.DirectSalePayment")
        if Direct is not None:
            total += Direct.objects.filter(
                date__gte=start, date__lte=end,
                status__in=("completed", "confirmed")).aggregate(
                t=Sum("total_sale_value"))["t"] or D0
        Payment = _m("api_v1.WarehousePayment")
        if Payment is not None:
            total += Payment.objects.filter(
                date__gte=start, date__lte=end).aggregate(
                t=Sum("amount"))["t"] or D0
    return total



def direct_rev_total(by_material):
    return sum((dec(by_material[m]["revenue"]["direct"], D0)
                for m in by_material), D0)


def sm_rev_total(by_material):
    return sum((dec(by_material[m]["revenue"]["sales_managers"], D0)
                for m in by_material), D0)


def wh_rev_total(by_material, legacy=D0):
    return sum((dec(by_material[m]["revenue"]["warehouse"], D0)
                for m in by_material), D0) + legacy


def _labour_sold_total(by_material):
    vals = [by_material[m]["production_costs"].get("labour")
            for m in ("maize", "wheat")]
    if any(v is None for v in vals):
        return None
    return money_s(sum((dec(v, D0) for v in vals), D0))


def _fp_chart_data(direct, sales_managers, warehouse, bran,
                   by_material=None, bran_rows=None):
    """Direct / Sales Managers / Warehouse / Bran, separate rows
    for pie and histogram. Amounts are revenue; bran quantity is
    bags, never packs."""
    packs = {"direct": D0, "sales_managers": D0, "warehouse": D0}
    if by_material:
        for src in packs:
            packs[src] = sum(
                (dec(by_material[m]["packs_sold"][src], D0)
                 for m in by_material), D0)
    bran_bags = sum((Decimal(r.qty_sacks or 0)
                     for r in (bran_rows or [])), D0)
    rows = [
        {"key": "direct", "label": "Direct", "amount": money_s(direct),
         "packs": s(packs["direct"]), "unit": "packs"},
        {"key": "sales_managers", "label": "Sales Managers",
         "amount": money_s(sales_managers),
         "packs": s(packs["sales_managers"]), "unit": "packs"},
        {"key": "warehouse", "label": "Warehouse",
         "amount": money_s(warehouse),
         "packs": s(packs["warehouse"]), "unit": "packs"},
        {"key": "bran", "label": "Bran", "amount": money_s(bran),
         "packs": "0", "bags": s(bran_bags), "unit": "bags"},
    ]
    total = direct + sales_managers + warehouse + bran
    for row in rows:
        row["share_pct"] = (
            money_s(dec(row["amount"], D0) * Decimal("100") / total)
            if total > 0 else "0.00")
    return rows


def _fp_normalise(perf):
    """Separate expenses/commission/target bonus on any FP payload,
    including a stored closed-month snapshot written before
    2026-12-31 combined them into the expenses card. Net already
    deducted each once, so net is unchanged."""
    if not isinstance(perf, dict) or perf.get("month") == "all":
        return perf
    cards = perf.setdefault("cards", {})
    expenses = perf.get("expenses")
    if expenses is None:
        expenses = cards.get("expenses")
    commission = perf.get("commission", cards.get("commission"))
    bonus = perf.get("target_bonus", perf.get(
        "bonus", cards.get("target_bonus", cards.get("bonus"))))
    if expenses is not None:
        perf["expenses"] = expenses
        perf["expenses_total"] = expenses
        perf["expenses_card"] = expenses
        perf["other_expenses"] = expenses
        cards["expenses"] = expenses
        cards["other_expenses"] = expenses
    if commission is not None:
        perf["commission"] = commission
        perf["commission_total"] = commission
        cards["commission"] = commission
    if bonus is not None:
        perf["bonus"] = bonus
        perf["target_bonus"] = bonus
        perf["bonus_total"] = bonus
        perf["target_bonus_total"] = bonus
        cards["bonus"] = bonus
        cards["target_bonus"] = bonus
    by_material = perf.get("by_material") or {}
    if by_material:
        cards.setdefault(
            "production_cost_maize",
            (by_material.get("maize") or {}).get(
                "production_cost_total"))
        cards.setdefault(
            "production_cost_wheat",
            (by_material.get("wheat") or {}).get(
                "production_cost_total"))
        if "labour_cost_sold_basis" not in perf:
            try:
                perf["labour_cost_sold_basis"] = _labour_sold_total(
                    by_material)
            except Exception:
                perf["labour_cost_sold_basis"] = None
    if "chart_data" not in perf:
        revenue = perf.get("revenue") or {}
        perf["chart_data"] = _fp_chart_data(
            dec(revenue.get("direct"), D0),
            dec(revenue.get("sales_managers"), D0),
            dec(revenue.get("warehouse"), D0),
            dec(revenue.get("bran"), D0), by_material or None)
        perf.setdefault("charts", {})["revenue_by_source"] = \
            perf["chart_data"]
    if "owed_to_company" not in perf and perf.get("month"):
        try:
            from .aggregates import owed_to_company as _owed_fn
            owed = _owed_fn(month=perf["month"])
            perf["owed_to_company"] = owed
            perf["owed_total"] = owed["owed_total"]
            perf["money_still_owed"] = owed["owed_total"]
            perf["owed_by_source"] = dict(owed["components"])
            perf["owed_basis"] = owed["basis"]
        except Exception:
            pass
    return perf


def _fp_period(start, end, key):
    """Financial Performance (contract 2026-12-30b).

    Revenue: direct + Sales Manager/team packs sold, warehouse money
    actually recorded on results (packs sold = money / price), bran
    money actually received. Goods sent out are not sales.
    Production cost: packs sold / 8.3 bags per material x raw,
    labour and single cleaner rates effective on each sale date
    (snapshot, never repriced), plus empty sack cost x packs sold.
    No staff cost. Expenses, commission and target bonus are
    separate figures, each deducted once in net, never combined."""
    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    Direct = _m("sales.DirectSalePayment")
    BranSale = _m("production.BrandSale")
    Expense = _m("pricing.OperationalExpense")
    Payment = _m("api_v1.WarehousePayment")
    Packaging = _m("pricing.PackagingCostConfig")
    from .contract_b import current_bill_rate, current_labour_rate

    def rows(model, **flt):
        if model is None:
            return []
        return list(model.objects.filter(
            date__gte=start, date__lte=end, **flt).order_by("date", "id"))

    direct_rows = [r for r in rows(Direct)
                   if r.status in ("completed", "confirmed")]
    reported_rows = rows(Reported)
    team_rows = rows(Team, is_corrected=False)
    wh_rows = rows(Payment)
    bran_rows = rows(BranSale)

    # Sale events per material: (date, packs) for snapshot costing.
    events = {m: [] for m in ("maize", "wheat")}
    by_material = {}
    revenue_total = D0
    production_total = D0
    production_known = True
    commission_total = D0
    missing = []
    collected_by = {"direct": D0, "sales_managers": D0,
                    "warehouse": D0, "bran": D0}
    owed_by = {"direct": D0, "sales_managers": D0,
               "warehouse": D0, "bran": D0}

    for mat in ("maize", "wheat"):
        d_rows = [r for r in direct_rows if r.material_type == mat]
        r_rows = [r for r in reported_rows if r.material == mat]
        t_rows = [r for r in team_rows if r.material_type == mat]
        w_rows = [r for r in wh_rows if (r.material or "") == mat]
        direct_packs = sum((Decimal(r.qty_sold or 0) for r in d_rows), D0)
        direct_rev = sum((Decimal(r.total_sale_value or 0) for r in d_rows), D0)
        sm_packs = sum((Decimal(r.packs or 0) for r in r_rows), D0) + \
            sum((Decimal(r.qty_sold or 0) for r in t_rows), D0)
        sm_rev = sum((Decimal(r.total or 0) for r in r_rows), D0) + \
            sum((Decimal(r.gross_value or 0) for r in t_rows), D0)
        commission_total += sum(
            (Decimal(r.commission_amount or 0) for r in r_rows), D0) + sum(
            (Decimal(r.commission_amount or 0) for r in t_rows), D0)
        wh_rev = sum((Decimal(r.amount or 0) for r in w_rows), D0)
        wh_packs = D0
        for r in w_rows:
            if r.sold_packs is not None:
                wh_packs += Decimal(r.sold_packs)
            elif r.unit_price:
                wh_packs += Decimal(r.amount or 0) / Decimal(r.unit_price)
        packs_sold = direct_packs + sm_packs + wh_packs
        revenue = direct_rev + sm_rev + wh_rev
        revenue_total += revenue
        for r in d_rows:
            events[mat].append((r.date, Decimal(r.qty_sold or 0)))
            collected_by["direct"] += Decimal(
                r.amount_received_cash or 0) + Decimal(
                r.amount_received_transfer or 0)
            owed_by["direct"] += max(D0, Decimal(r.total_sale_value or 0)
                                     - Decimal(r.amount_received_cash or 0)
                                     - Decimal(r.amount_received_transfer or 0))
        for r in r_rows:
            events[mat].append((r.date, Decimal(r.packs or 0)))
            collected_by["sales_managers"] += Decimal(r.amount_paid or 0)
            owed_by["sales_managers"] += max(
                D0, Decimal(r.expected_company_amount or 0)
                - Decimal(r.amount_paid or 0))
        for r in t_rows:
            events[mat].append((r.date, Decimal(r.qty_sold or 0)))
            collected_by["sales_managers"] += Decimal(r.amount_returned or 0)
            owed_by["sales_managers"] += max(
                D0, Decimal(r.net_due_to_company or 0)
                - Decimal(r.amount_returned or 0))
        for r in w_rows:
            packs = Decimal(r.sold_packs) if r.sold_packs is not None else (
                Decimal(r.amount or 0) / Decimal(r.unit_price)
                if r.unit_price else D0)
            events[mat].append((r.date, packs))
            collected_by["warehouse"] += Decimal(r.amount or 0)
        # Snapshot costing per sale date. Dash/null ONLY for a cost
        # that is not set for packs actually sold (2026-12-31): a
        # set cost always shows its amount, and a material with no
        # packs sold shows 0 (its production cost is truly zero,
        # never a dash). One unset cost never blanks the set costs
        # beside it.
        parts = {"raw_material": D0, "labour": D0, "cleaner": D0,
                 "cleaning": D0, "bill": D0, "electricity": D0,
                 "empty_sacks": D0, "packaging": D0}
        part_known = {k: True for k in parts}
        if packs_sold > 0:
            for on, packs in events[mat]:
                if packs <= 0:
                    continue
                bags = packs / PACKS_PER_BAG
                raw_rate = _raw_cost_per_bag(mat, on)
                labour_rate, cleaner_rate = current_labour_rate(on)
                bill_rate = current_bill_rate(on)
                pack_cfg = Packaging.get_active_config(on) if Packaging else None
                sack_rate = pack_cfg.cost_per_sack if pack_cfg else None
                for label, rate_value, part_keys in (
                        (f"raw material cost per bag ({mat})", raw_rate,
                         ("raw_material",)),
                        ("labour cost per bag", labour_rate, ("labour",)),
                        ("cleaner cost per bag", cleaner_rate,
                         ("cleaner", "cleaning")),
                        ("bill cost per bag (electricity)", bill_rate,
                         ("bill", "electricity")),
                        ("empty sack cost per pack", sack_rate,
                         ("empty_sacks", "packaging"))):
                    if rate_value is None:
                        missing.append(label)
                        for _pk in part_keys:
                            part_known[_pk] = False
                if raw_rate is not None:
                    parts["raw_material"] += bags * raw_rate
                if labour_rate is not None:
                    parts["labour"] += bags * labour_rate
                if cleaner_rate is not None:
                    parts["cleaner"] += bags * cleaner_rate
                    parts["cleaning"] += bags * cleaner_rate
                if bill_rate is not None:
                    parts["bill"] += bags * bill_rate
                    parts["electricity"] += bags * bill_rate
                if sack_rate is not None:
                    parts["empty_sacks"] += packs * sack_rate
                    parts["packaging"] += packs * sack_rate
        bags_equiv = packs_sold / PACKS_PER_BAG if packs_sold else D0
        known = all(part_known[k] for k in
                    ("raw_material", "labour", "cleaner", "bill",
                     "empty_sacks"))
        if not known:
            # Total is unknown while a needed cost is unset; the
            # set parts still show their own amounts below.
            mat_production = None
            production_known = False
        else:
            mat_production = (parts["raw_material"] + parts["labour"]
                              + parts["cleaner"] + parts["bill"]
                              + parts["empty_sacks"]
                              ).quantize(Decimal("0.01"))
            production_total += mat_production
        rates_now = cost_rates(end)
        by_material[mat] = {
            "packs_sold": {
                "direct": s(direct_packs),
                "sales_managers": s(sm_packs),
                "warehouse": s(wh_packs),
                "total": s(packs_sold),
            },
            "revenue": {
                "direct": money_s(direct_rev),
                "sales_managers": money_s(sm_rev),
                "warehouse": money_s(wh_rev),
                "total": money_s(revenue),
            },
            "raw_bags_equivalent": str(
                bags_equiv.quantize(Decimal("0.0001"))),
            "bags_used": str(bags_equiv.quantize(Decimal("0.0001"))),
            "sacks_used": s(packs_sold),
            "packaging_sacks_used": s(packs_sold),
            "production_costs": {
                k: money_s(v.quantize(Decimal("0.01"))
                           if part_known[k] else None)
                for k, v in parts.items()},
            "production_cost_total": money_s(mat_production),
            "production_cost_known": known,
            "rates": {
                "raw_material_per_bag": rates_now["raw_material_cost_per_bag"][mat],
                "labour_per_bag": rates_now["labour_per_bag"],
                "cleaner_per_bag": rates_now["cleaner_per_bag"],
                "cleaning_per_bag": rates_now["cleaner_per_bag"],
                "bill_per_bag": rates_now["bill_per_bag"],
                "bill_cost_per_bag": rates_now["bill_cost_per_bag"],
                "electricity_per_bag": rates_now["electricity_per_bag"],
                "raw_cost_source": rates_now["raw_cost_source"][mat],
                "empty_sack_per_pack": rates_now["empty_sack_cost_per_pack"],
                "packaging_per_pack": rates_now["empty_sack_cost_per_pack"],
            },
            "records": {
                "direct_sales": [r.pk for r in d_rows],
                "reported_sales": [r.pk for r in r_rows],
                "team_sales": [r.pk for r in t_rows],
                "warehouse_results": [r.pk for r in w_rows],
            },
        }
    # Follow-up money collected in the period (cash basis for
    # collected; owed below is reduced by all follow-ups on the
    # period's sales, whenever paid).
    DirectFollow = _m("sales.DirectSaleFollowUpPayment")
    direct_follow_period = D0
    if DirectFollow is not None:
        direct_follow_period = DirectFollow.objects.filter(
            date__gte=start, date__lte=end,
            sale__status__in=("completed", "confirmed")).aggregate(
            t=Sum("amount"))["t"] or D0
        collected_by["direct"] += direct_follow_period
        # Owed direct: stored balance already reflects follow-ups.
        owed_by["direct"] = sum(
            (max(D0, Decimal(r.balance or 0)) for r in direct_rows), D0)
    CustFollow = _m("commerce.ReportedCustomerPayment")
    reported_follow_period = D0
    if CustFollow is not None:
        reported_follow_period = CustFollow.objects.filter(
            date__gte=start, date__lte=end).aggregate(
            t=Sum("amount"))["t"] or D0
        collected_by["sales_managers"] += reported_follow_period
        if reported_rows:
            _follow_by_sale = {
                row["sale_id"]: row["t"] or D0
                for row in CustFollow.objects.filter(
                    sale_id__in=[r.pk for r in reported_rows]
                ).values("sale_id").annotate(t=Sum("amount"))}
            # Recompute reported part of SM owed with follow-ups;
            # team part was added alongside, so rebuild both.
            owed_by["sales_managers"] = sum(
                (max(D0, Decimal(r.expected_company_amount or 0)
                     - Decimal(r.amount_paid or 0)
                     - Decimal(_follow_by_sale.get(r.pk, D0)))
                 for r in reported_rows), D0) + sum(
                (max(D0, Decimal(r.net_due_to_company or 0)
                     - Decimal(r.amount_returned or 0))
                 for r in team_rows), D0)
    # Legacy warehouse payments with no material: revenue + collected
    # count in totals, never double-counted in a material.
    legacy_wh = [r for r in wh_rows if (r.material or "") not in ("maize", "wheat")]
    legacy_wh_rev = sum((Decimal(r.amount or 0) for r in legacy_wh), D0)
    revenue_total += legacy_wh_rev
    collected_by["warehouse"] += legacy_wh_rev
    # Warehouse still owed: outstanding at period end (all
    # deliveries/payments/returns up to period end), labelled as
    # such -- it is not only this period's warehouse sales.
    try:
        from .contract_b import warehouse_account_rows
        owed_by["warehouse"] = sum(
            (dec(a["owe"], D0)
             for a in warehouse_account_rows(as_of=end)), D0)
    except Exception:
        pass
    bran_received = sum(
        (Decimal(r.amount_cash or 0) + Decimal(r.amount_transfer or 0)
         for r in bran_rows), D0)
    bran_total = sum((Decimal(r.total_amount or 0) for r in bran_rows), D0)
    revenue_total += bran_received
    collected_by["bran"] += bran_received
    owed_by["bran"] += max(D0, bran_total - bran_received)
    gross_sales_revenue = revenue_total - bran_received
    bonus_total, bonus_refs = _bonus_for_period(
        start, end, gross_sales_revenue)
    expenses_total = D0
    expenses_excluded = D0
    expense_refs = []
    if Expense is not None:
        # Complete on record; legacy pending rows count too, only a
        # legacy rejected row is left out.
        for e in Expense.objects.filter(
                date__gte=start, date__lte=end).exclude(status="rejected"):
            if _is_cost_category(e):
                expenses_excluded += e.amount
            else:
                expenses_total += e.amount
                expense_refs.append(e.pk)
    # Expenses, commission and target bonus are separate figures,
    # never combined into one card/total (2026-12-31); net deducts
    # each of them once.
    production_costs = production_total if production_known else None
    gross = revenue_total - production_costs \
        if production_costs is not None else None
    net = (gross - expenses_total - commission_total - bonus_total
           if gross is not None else None)
    collected = sum(collected_by.values(), D0)
    # Owed: the one owed-to-company source for this month
    # (outstanding at month end; live for the current month).
    from .aggregates import owed_to_company as _owed_fn
    _owed = (_owed_fn(month=key) if parse_month(key)
             else _owed_fn(as_of=end))
    still_owed = dec(_owed["owed_total"], D0)
    missing = sorted(set(missing))
    net_label = ("Break-even" if net is not None and net == 0
                 else "Net Loss" if net is not None and net < 0
                 else "Net Profit")
    return {
        "month": key,
        "period_start": start.isoformat(), "period_end": end.isoformat(),
        "cards": {
            "total_revenue": money_s(revenue_total),
            "production_costs": money_s(production_costs),
            "production_cost_maize":
                by_material["maize"]["production_cost_total"],
            "production_cost_wheat":
                by_material["wheat"]["production_cost_total"],
            "expenses": money_s(expenses_total),
            "other_expenses": money_s(expenses_total),
            "commission": money_s(commission_total),
            "target_bonus": money_s(bonus_total),
            "bonus": money_s(bonus_total),
            "net_profit": money_s(net),
            "net_label": net_label,
        },
        "revenue": {
            "direct": money_s(sum(
                (dec(by_material[m]["revenue"]["direct"], D0)
                 for m in by_material), D0)),
            "sales_managers": money_s(sum(
                (dec(by_material[m]["revenue"]["sales_managers"], D0)
                 for m in by_material), D0)),
            "warehouse": money_s(sum(
                (dec(by_material[m]["revenue"]["warehouse"], D0)
                 for m in by_material), D0) + legacy_wh_rev),
            "bran": money_s(bran_received),
            "total": money_s(revenue_total),
        },
        "by_material": by_material,
        "bran_revenue": money_s(bran_received),
        "gross_profit": money_s(gross),
        "commission": money_s(commission_total),
        "commission_total": money_s(commission_total),
        "bonus": money_s(bonus_total),
        "target_bonus": money_s(bonus_total),
        "bonus_total": money_s(bonus_total),
        "target_bonus_total": money_s(bonus_total),
        "expenses": money_s(expenses_total),
        "expenses_total": money_s(expenses_total),
        "expenses_card": money_s(expenses_total),
        "expenses_excluded_as_cost_rates": money_s(expenses_excluded),
        "other_expenses": money_s(expenses_total),
        "production_costs": money_s(production_costs),
        "net_profit": money_s(net),
        "net_label": net_label,
        "money_collected": money_s(collected),
        "money_still_owed": money_s(still_owed),
        "owed_to_company": _owed,
        "owed_total": _owed["owed_total"],
        "collected_by_source": {k: money_s(v) for k, v in collected_by.items()},
        # Owed by the three owed-to-company components.
        "owed_by_source": {
            "sales_managers": _owed["components"]["sales_managers"],
            "warehouses": _owed["components"]["warehouses"],
            "general_manager":
                _owed["components"]["general_manager"]},
        # Period-sale detail kept separate (not the owed total,
        # and not GM/SM debt): customer unpaid on this period's
        # direct/SM/bran sales. Owed to company above is SM sold
        # not sent + unsold packs, warehouses unpaid packs, and
        # GM direct + manager money not yet sent to MD.
        "period_owed_detail": {k: money_s(v)
                               for k, v in owed_by.items()},
        "period_owed_detail_basis": (
            "Customer unpaid on this period's sales only; not "
            "the owed-to-company total and not GM debt."),
        "followup_collected": {
            "direct": money_s(direct_follow_period),
            "reported": money_s(reported_follow_period)},
        "collected_basis": ("Money received in the period, "
                            "including direct/reported follow-up "
                            "payments dated in the period."),
        "owed_basis": _owed["basis"],
        "warehouse_owed_scope": "outstanding_at_period_end",
        # Chart data: Direct / Sales Managers / Warehouse / Bran
        # always separate (bran bags are never packs).
        "chart_data": _fp_chart_data(
            direct_rev_total(by_material), sm_rev_total(by_material),
            wh_rev_total(by_material, legacy_wh_rev), bran_received,
            by_material, bran_rows),
        "charts": {
            "revenue_by_source": _fp_chart_data(
                direct_rev_total(by_material),
                sm_rev_total(by_material),
                wh_rev_total(by_material, legacy_wh_rev),
                bran_received, by_material, bran_rows),
            "production_cost_by_material": [
                {"key": m, "label": m.title(),
                 "amount": by_material[m]["production_cost_total"]}
                for m in ("maize", "wheat")],
        },
        # Labour deducted on the sold basis (packs sold / 8.3 bags
        # x labour rate); null only when the labour rate is unset.
        "labour_cost_sold_basis": _labour_sold_total(by_material),
        "rates": cost_rates(end),
        "missing_rates": missing,
        "missing_cost_prompt": (
            "Set the missing cost in Control > Costs: "
            + ", ".join(missing) if missing else None),
        "records": {
            "direct_sales": [r.pk for r in direct_rows],
            "reported_sales": [r.pk for r in reported_rows],
            "team_sales": [r.pk for r in team_rows],
            "warehouse_results": [r.pk for r in wh_rows],
            "bran_sales": [r.pk for r in bran_rows],
            "expenses": expense_refs,
            "bonus_targets": bonus_refs,
        },
        "basis": ("1 raw bag = 83 kg flour = 8.3 packs of 10 kg. "
                  "Bags used = packs sold / 8.3 per material. "
                  "Raw cost is the weighted actual procurement "
                  "price; bill (electricity), labour and cleaner are "
                  "per equivalent bag sold, empty sack per pack sold. "
                  "Warehouse revenue is money recorded on results; "
                  "packs sold = money / price. Bran revenue is money "
                  "received. Direct sales count only when "
                  "completed/confirmed; team only when not "
                  "corrected. No staff cost. Goods sent out are "
                  "not sales."),
    }

def financial_performance(month=None):
    """MD Financial Performance (item 9): month=current|last|all|
    YYYY-MM (default current). Closed months return their stored
    snapshot so later cost changes never alter past months."""
    today = timezone.localdate()
    raw = str(month or "current").lower()
    if raw == "all":
        # Each month with recorded sales + grand total.
        months = set()
        for label in ("commerce.ReportedSale", "sales.DirectSalePayment",
                      "sales.SalesResult", "production.BrandSale",
                      "api_v1.WarehousePayment",
                      "finished_store.WarehouseDelivery",
                      "pricing.OperationalExpense",
                      "bag_stock.MillingRecord"):
            model = _m(label)
            if model is None:
                continue
            for d in model.objects.values_list("date", flat=True):
                months.add(month_of(d))
        rows = []
        for key in sorted(months)[-60:]:
            start, end, _k = parse_month(key)
            rows.append(_fp_period(start, end, key))
        def _sum_rows(field):
            vals = [dec(r["cards"].get(field)) for r in rows]
            if any(v is None for v in vals):
                return None
            return money_s(sum(vals, D0))
        def _sum_top(field):
            vals = [dec(r.get(field)) for r in rows]
            if any(v is None for v in vals):
                return None
            return money_s(sum(vals, D0))
        from .aggregates import owed_to_company as _owed_fn
        _owed = _owed_fn()
        _rev = {src: sum((dec(r["revenue"][src], D0) for r in rows), D0)
                for src in ("direct", "sales_managers", "warehouse",
                            "bran")}
        _chart = _fp_chart_data(_rev["direct"], _rev["sales_managers"],
                                _rev["warehouse"], _rev["bran"])
        # Packs/bags on the chart from the month rows, separate.
        for row in _chart:
            if row["key"] == "bran":
                row["bags"] = s(sum(
                    (dec(next((c["bags"] for c in r["chart_data"]
                               if c["key"] == "bran"), 0), D0)
                     for r in rows), D0))
            else:
                row["packs"] = s(sum(
                    (dec(next((c["packs"] for c in r["chart_data"]
                               if c["key"] == row["key"]), 0), D0)
                     for r in rows), D0))
        return {
            "month": "all", "period": "all",
            "months": rows,
            "cards": {
                "total_revenue": _sum_rows("total_revenue"),
                "production_costs": _sum_rows("production_costs"),
                "production_cost_maize":
                    _sum_rows("production_cost_maize"),
                "production_cost_wheat":
                    _sum_rows("production_cost_wheat"),
                # Separate, never combined.
                "expenses": _sum_rows("expenses"),
                "other_expenses": _sum_rows("expenses"),
                "commission": _sum_rows("commission"),
                "target_bonus": _sum_rows("target_bonus"),
                "bonus": _sum_rows("target_bonus"),
                "net_profit": _sum_rows("net_profit"),
                "net_label": ("Break-even" if dec(_sum_rows("net_profit")) == 0
                    else "Net Loss" if (
                    dec(_sum_rows("net_profit")) is not None and
                    dec(_sum_rows("net_profit")) < 0)
                    else "Net Profit"),
            },
            "expenses": _sum_top("expenses"),
            "expenses_total": _sum_top("expenses"),
            "other_expenses": _sum_top("expenses"),
            "commission": _sum_top("commission"),
            "commission_total": _sum_top("commission"),
            "target_bonus": _sum_top("target_bonus"),
            "bonus": _sum_top("target_bonus"),
            "bonus_total": _sum_top("target_bonus"),
            "chart_data": _chart,
            "charts": {"revenue_by_source": _chart},
            "owed_to_company": _owed,
            "owed_total": _owed["owed_total"],
            "money_still_owed": _owed["owed_total"],
            "owed_by_source": dict(_owed["components"]),
            "owed_basis": _owed["basis"],
            "grand_total": {
                "revenue": _sum_rows("total_revenue"),
                "production_costs": _sum_rows("production_costs"),
                "production_cost_maize":
                    _sum_rows("production_cost_maize"),
                "production_cost_wheat":
                    _sum_rows("production_cost_wheat"),
                "expenses": _sum_rows("expenses"),
                "other_expenses": _sum_rows("expenses"),
                "commission": _sum_rows("commission"),
                "target_bonus": _sum_rows("target_bonus"),
                "bonus": _sum_rows("target_bonus"),
                "net_profit": _sum_rows("net_profit"),
            },
            "missing_rates": sorted({
                m for r in rows for m in r["missing_rates"]}),
        }
    if raw == "current":
        key = current_month(today)
    elif raw == "last":
        key = shift_month(current_month(today), -1)
    else:
        bounds = parse_month(raw)
        if not bounds:
            return {"error": "Choose a valid month (YYYY-MM).",
                    "month": raw}
        key = bounds[2]
    Summary = _m("api_v1.MonthlySummary")
    if Summary is not None and key < current_month(today):
        obj = Summary.objects.filter(month=key).first()
        if obj is not None and (obj.summary or {}).get(
                "financial_performance"):
            return _fp_normalise(
                obj.summary["financial_performance"])
    start, end, _k = parse_month(key)
    return _fp_normalise(_fp_period(start, end, key))


# ---------------------------------------------------------------- monthly
def _opening_position(as_of=None):
    """Stock / owed / outstanding / Pending carried into a new month.
    Computed live from records; never erases anything."""
    opening = {"as_of": as_of.isoformat() if as_of else None}
    try:
        from .balances import stock_by_location, bran_balances
        opening["stock_by_location"] = stock_by_location()
        opening["bran"] = bran_balances()
    except Exception:
        opening["stock_by_location"] = {}
    # Opening at `as_of` (the 1st of the new month) is the owed
    # position at the previous month end, carried forward.
    _owed_as_of = as_of - timedelta(days=1) if as_of else None
    try:
        from .aggregates import owed_to_company, aged_handovers
        opening["owed_to_company"] = owed_to_company(
            as_of=_owed_as_of) if _owed_as_of else owed_to_company()
        aged = aged_handovers("md", None)
        opening["pending_handovers"] = {
            k: aged.get(k) for k in ("total", "buckets") if k in aged}
    except Exception:
        pass
    try:
        from .contract_b import warehouse_account_rows
        wh = warehouse_account_rows(as_of=_owed_as_of) \
            if _owed_as_of else warehouse_account_rows()
        opening["warehouse_outstanding"] = money_s(
            sum((dec(a["owe"], D0) for a in wh), D0))
        opening["warehouses"] = [
            {"warehouse_name": a["warehouse_name"],
             "outstanding": a["outstanding"],
             "packs_received": a["packs_received"]} for a in wh]
    except Exception:
        wh = warehouse_accounts()
        opening["warehouse_outstanding"] = money_s(
            sum((dec(a["outstanding"], D0) for a in wh), D0))
        opening["warehouses"] = [
            {"warehouse_name": a["warehouse_name"],
             "outstanding": a["outstanding"],
             "packs_received": a["packs_received"]} for a in wh]
    return opening


def month_summary(month):
    """Totals for one month + opening carried into the next."""
    bounds = parse_month(month)
    if not bounds:
        return None
    start, end, key = bounds
    perf = financial_performance(key)
    summary = {
        "month": key,
        "period_start": start.isoformat(), "period_end": end.isoformat(),
        "revenue_total": perf["cards"]["total_revenue"],
        "revenue": perf["revenue"],
        "production_costs": perf["production_costs"],
        "expenses": perf["expenses"],
        "expenses_total": perf["expenses"],
        "other_expenses": perf["other_expenses"],
        "commission": perf["commission"],
        "commission_total": perf["commission"],
        "target_bonus": perf["target_bonus"],
        "bonus": perf["bonus"],
        "owed_to_company": perf.get("owed_to_company"),
        "money_still_owed": perf.get("money_still_owed"),
        "profit": perf["net_profit"],
        "net_profit": perf["net_profit"],
        "gross_profit": perf["gross_profit"],
        "financial_performance": perf,
    }
    return summary


def close_month(month, user=None, automatic=False):
    """Close `month` once: summary + opening as of the 1st of the
    next month are snapshotted and immutable afterwards."""
    Summary = _m("api_v1.MonthlySummary")
    bounds = parse_month(month)
    if Summary is None or not bounds:
        return None
    existing = Summary.objects.filter(month=bounds[2]).first()
    if existing is not None:
        return existing
    summary = month_summary(month)
    opening = _opening_position(as_of=bounds[1] + timedelta(days=1))
    obj, _created = Summary.objects.get_or_create(
        month=bounds[2],
        defaults={"summary": summary, "opening": opening,
                  "created_by_id": getattr(user, "pk", None),
                  "created_by_name": getattr(user, "full_name", "") or "",
                  "automatic": automatic})
    return obj


def ensure_month_rollover(today=None):
    """Close every elapsed month not yet closed (up to 36), oldest
    first, so skipping months never loses a summary/opening."""
    today = today or timezone.localdate()
    prev = shift_month(current_month(today), -1)
    Summary = _m("api_v1.MonthlySummary")
    if Summary is None:
        return None
    done = set(Summary.objects.values_list("month", flat=True))
    if prev in done and done:
        # Still fill any earlier gap.
        pass
    # No summaries yet: close last month only (cheap, and opening
    # carries everything forward). With summaries, fill gaps from
    # the first closed month onward, at most 36 months back.
    start_month = prev
    if done:
        start_month = max(shift_month(prev, -35), min(done))
    closed = []
    month = start_month
    while month <= prev:
        if month not in done:
            # Only close months from the first month with records or
            # an existing summary onward; empty pre-history is skipped
            # unless it is last month.
            if month == prev or done:
                closed.append(close_month(month, automatic=True))
                done.add(month)
        month = shift_month(month, 1)
    return closed[-1] if closed else None


def _month_has_records(month):
    bounds = parse_month(month)
    if not bounds:
        return False
    start, end, _key = bounds
    for label in ("commerce.ReportedSale", "sales.DirectSalePayment",
                  "sales.SalesResult", "api_v1.WarehousePayment",
                  "finished_store.WarehouseDelivery",
                  "bag_stock.MillingRecord",
                  "pricing.OperationalExpense"):
        model = _m(label)
        if model is not None and model.objects.filter(
                date__gte=start, date__lte=end).exists():
            return True
    return False


# ----------------------------------------------------------------- act-as
ROLE_LABELS = {
    "raw_store": "Procurement Officer",
    "production": "Production Officer",
    "finished_store": "Finished Goods Store Officer",
    "sales_manager": "Sales Manager",
    "gm": "General Manager (GM)",
    "md": "Managing Director (MD)",
}


def record_act_as(resource, record_id, action, actor, target, acted_role):
    Attribution = _m("api_v1.ActAsAttribution")
    if Attribution is None or actor is None or target is None:
        return None
    return Attribution.objects.create(
        resource=resource or "", record_id=str(record_id or ""),
        action=action or "", actor_id=actor.pk,
        actor_name=getattr(actor, "full_name", "") or
        getattr(actor, "username", ""),
        target_id=target.pk,
        target_name=getattr(target, "full_name", "") or
        getattr(target, "username", ""),
        acted_role=acted_role or "")


def attribution_for(resource, record_id):
    Attribution = _m("api_v1.ActAsAttribution")
    if Attribution is None or record_id in (None, ""):
        return None
    row = Attribution.objects.filter(
        resource=resource, record_id=str(record_id)).order_by("-id").first()
    if row is None:
        return None
    return {
        "recorded_by": row.actor_name,
        "recorded_by_id": row.actor_id,
        "acted_role": row.acted_role,
        "acted_role_label": ROLE_LABELS.get(row.acted_role, row.acted_role),
        "on_behalf_of": row.target_name,
        "on_behalf_of_id": row.target_id,
        "act_as": True,
    }
