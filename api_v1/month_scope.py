"""Month semantics for dashboard / home / custody / stock / money
(Sarah 2026-12-30f: choosing a month must filter the cards and the
history; a month with no records is zero, never the current figures).

Semantics, one definition everywhere:

* No month, or the current month: live custody balances (what is in
  hand now, including stock/money/Pending carried forward from
  earlier months -- carry-forward is never erased), and month-to-date
  activity for flow figures (sales etc.).
* A past (or future) month ``?month=YYYY-MM``: that month's recorded
  activity only. Balance rows are the net movement recorded in that
  month per location/material (in minus out, from the dated records
  listed in ``month_location_rows``), Pending is the still-open part
  of handovers dated in that month, and Available = Total - Pending
  as everywhere else. A month with no records is therefore exactly
  zero on every card. Money/sales/owed figures are likewise that
  month's recorded amounts. History rows are only that month's.
* Opening/closing stock is NOT invented from activity: the month-end
  snapshot taken at close (MonthlySummary.opening, the carry-forward
  into the next month) is exposed separately as ``opening_balances``
  / ``closing_balances`` on the monthly endpoint and as
  ``month_opening`` on dashboard/custody when a snapshot exists;
  otherwise it is null (unknown), never zero and never current stock.
* Operational queues (needs-action, unread) always stay current:
  they are work waiting now, not a month figure.

Invalid month values are a client error (422) on the endpoints that
accept ``month``; they never silently fall back to current figures.
"""
from decimal import Decimal

from django.apps import apps
from django.db.models import Sum
from django.utils import timezone

MATERIALS = ("maize", "wheat")
OPEN_GOODS = ("pending", "partial", "disputed")


def _m(label):
    try:
        return apps.get_model(label)
    except (LookupError, ValueError):
        return None


def _dec(v):
    try:
        d = Decimal(str(v or 0))
    except Exception:
        return Decimal("0")
    return d if d.is_finite() else Decimal("0")


def parse(raw):
    from .changes_20261230 import parse_month
    return parse_month(raw) if raw else None


def is_valid(raw):
    return parse(raw) is not None


def is_current(raw, today=None):
    bounds = parse(raw)
    if bounds is None:
        return True
    today = today or timezone.localdate()
    return bounds[0] <= today <= bounds[1]


def is_past_month(raw, today=None):
    """True when a valid month other than the current one is chosen."""
    return bool(raw) and is_valid(raw) and not is_current(raw, today)


def _sum(model, field, start, end, mat_field=None, mat=None, **flt):
    if model is None:
        return Decimal("0")
    if mat_field and mat:
        flt[mat_field] = mat
    v = model.objects.filter(date__gte=start, date__lte=end,
                             **flt).aggregate(t=Sum(field))["t"]
    return _dec(v)


def _open_remainder(model, start, end, mat, sent, received,
                    returned=None, mat_field="material",
                    statuses=OPEN_GOODS):
    if model is None:
        return Decimal("0")
    total = Decimal("0")
    qs = model.objects.filter(date__gte=start, date__lte=end,
                              status__in=statuses,
                              **{mat_field: mat})
    for o in qs:
        left = _dec(getattr(o, sent)) - _dec(getattr(o, received, 0)) \
            - _dec(getattr(o, "shortage_qty", 0))
        if returned:
            left -= _dec(getattr(o, returned, 0))
        total += left
    return total


def month_location_rows(month):
    """Balance rows (same shape/keys as balances.stock_by_location)
    for one month's recorded net movement. Empty month -> all zero."""
    from .balances import balance_row
    from .request_cache import memo as _memo
    return _memo(("month_location_rows", month),
                 lambda: _month_location_rows_impl(month))


def _month_location_rows_impl(month):
    from .balances import balance_row
    bounds = parse(month)
    if bounds is None:
        return []
    start, end, _key = bounds
    Receipt = _m("procurement.RawMaterialReceipt")
    Job = _m("bag_stock.CleaningJob")
    Return = _m("bag_stock.CleaningReturn")
    Transfer = _m("bag_stock.ProductionTransfer")
    Milling = _m("bag_stock.MillingRecord")
    Packaging = _m("bag_stock.PackagingRecord")
    Finished = _m("bag_stock.FinishedHandover")
    Sales = _m("bag_stock.SalesGoodsHandover")
    Delivery = _m("finished_store.WarehouseDelivery")
    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    Direct = _m("sales.DirectSalePayment")
    Dist = _m("sales.SalesDistributionRecord")
    BranIn = _m("production.BranReceipt")
    BranOut = _m("production.BrandSale")
    WhPay = _m("api_v1.WarehousePayment")
    WhReturn = _m("api_v1.WarehouseReturn")

    rows = []
    for mat in MATERIALS:
        receipts = _sum(Receipt, "num_bags", start, end,
                        "material_type", mat)
        issued = _sum(Job, "issued_bags", start, end, "material", mat)
        # Cleaning returns carry material through their job.
        returned_clean = Decimal("0")
        if Return is not None:
            returned_clean = _dec(Return.objects.filter(
                date__gte=start, date__lte=end, job__material=mat,
            ).aggregate(t=Sum("clean_bags"))["t"])
        to_prod = _sum(Transfer, "received_bags", start, end,
                       "material", mat)
        clean_pending = _open_remainder(
            Transfer, start, end, mat, "bags", "received_bags")
        milled_bags = _sum(Milling, "bags", start, end, "material", mat)
        flour_in = _sum(Milling, "powder_kg", start, end,
                        "material", mat)
        flour_out = _sum(Packaging, "powder_used_kg", start, end,
                         "material", mat)
        packs_made = _sum(Packaging, "packs", start, end,
                          "material", mat)
        fin_in = _sum(Finished, "received_packs", start, end,
                      "material", mat)
        fin_pending = _open_remainder(
            Finished, start, end, mat, "packs", "received_packs",
            "returned_packs")
        sales_in = _sum(Sales, "received_packs", start, end,
                        "material", mat)
        # Split by recipient role: SM packs and GM packs are
        # separate locations (2026-12-30g).
        sales_in_sm = sales_in_gm = Decimal("0")
        if Sales is not None:
            from .balances import officer_ids_for_role
            _sm_ids = set(officer_ids_for_role("sales_manager"))
            _gm_ids = set(officer_ids_for_role("gm"))
            for _rid, _qty in Sales.objects.filter(
                    date__gte=start, date__lte=end,
                    material=mat).values_list(
                    "recipient_id", "received_packs"):
                if _rid in _sm_ids:
                    sales_in_sm += _dec(_qty)
                elif _rid in _gm_ids:
                    sales_in_gm += _dec(_qty)
        sales_pending = _open_remainder(
            Sales, start, end, mat, "packs", "received_packs")
        wh_in = Decimal("0")
        wh_pending = Decimal("0")
        if Delivery is not None:
            for o in Delivery.objects.filter(
                    date__gte=start, date__lte=end, material_type=mat):
                received = int(o.received_quantity or 0)
                if o.status == "accepted" and received == 0:
                    received = int(o.quantity or 0)
                wh_in += received
                if o.status in ("pending", "partial"):
                    wh_pending += max(
                        int(o.quantity or 0) - received
                        - int(o.shortage_qty or 0), 0)
        reported_packs = _sum(Reported, "packs", start, end,
                              "material", mat)
        direct_packs = _sum(Direct, "qty_sold", start, end,
                            "material_type", mat,
                            status__in=("completed", "confirmed"))
        # Warehouse month activity is net too: sold recorded and
        # returns accepted in the month leave warehouse custody.
        wh_sold = Decimal("0")
        if WhPay is not None:
            for _amt, _sold, _price in WhPay.objects.filter(
                    date__gte=start, date__lte=end,
                    material=mat).values_list(
                    "amount", "sold_packs", "unit_price"):
                wh_sold += (_dec(_sold) if _sold is not None else
                            (_dec(_amt) / _dec(_price)
                             if _dec(_price) else Decimal("0")))
        wh_returned_accepted = _sum(
            WhReturn, "accepted_packs", start, end, "material", mat)
        wh_returned_pending = Decimal("0")
        if WhReturn is not None:
            for _packs, _acc in WhReturn.objects.filter(
                    date__gte=start, date__lte=end, material=mat,
                    status__in=("pending", "partial")).values_list(
                    "packs", "accepted_packs"):
                wh_returned_pending += max(
                    _dec(_packs) - _dec(_acc), Decimal("0"))
        team_given = _sum(Dist, "qty_given", start, end,
                          "material_type", mat)
        team_sold = _sum(Team, "qty_sold", start, end,
                         "material_type", mat, is_corrected=False)
        team_returned = _sum(Team, "qty_returned", start, end,
                             "material_type", mat, is_corrected=False)
        bran_in = _sum(BranIn, "qty_sacks", start, end,
                       "material_type", mat)
        bran_out = _sum(BranOut, "qty_sacks", start, end,
                        "material_type", mat)
        cleaning_net = issued - returned_clean
        team_net = team_given - team_sold - team_returned
        rows.extend([
            balance_row("raw_store_bags", f"Raw {mat.title()}", mat,
                        "bags", receipts - issued),
            balance_row("cleaning_bags", f"Cleaning {mat.title()}", mat,
                        "bags", cleaning_net, pending=cleaning_net),
            balance_row("clean_store_bags", f"Clean {mat.title()}", mat,
                        "bags", returned_clean - to_prod,
                        pending=clean_pending),
            balance_row("waiting_for_production_bags",
                        f"Waiting {mat.title()}", mat, "bags",
                        clean_pending, pending=clean_pending),
            balance_row("production_bags", f"Production {mat.title()}",
                        mat, "bags", to_prod - milled_bags),
            balance_row("milled_flour", f"Flour {mat.title()}", mat,
                        "kg", flour_in - flour_out),
            balance_row("production_packs", f"Pack {mat.title()}", mat,
                        "packs", packs_made - fin_in,
                        pending=fin_pending, pack_size_kg=10),
            balance_row("finished_store_packs",
                        f"Finished {mat.title()}", mat, "packs",
                        fin_in - sales_in - wh_in,
                        pending=sales_pending + wh_pending,
                        pack_size_kg=10),
            balance_row("sales_packs", f"Sales {mat.title()}", mat,
                        "packs",
                        sales_in_sm - reported_packs - team_given
                        + team_returned,
                        pack_size_kg=10),
            balance_row("gm_packs", f"GM {mat.title()}", mat,
                        "packs", sales_in_gm - direct_packs,
                        pack_size_kg=10),
            balance_row("team_packs", f"Team {mat.title()}", mat,
                        "packs", team_net, pending=team_net,
                        pack_size_kg=10),
            balance_row("warehouse_packs", f"Warehouse {mat.title()}",
                        mat, "packs",
                        wh_in - wh_sold - wh_returned_accepted,
                        pending=wh_returned_pending,
                        incoming=wh_pending,
                        pack_size_kg=10),
            balance_row("bran_bags", f"Bran {mat.title()}", mat, "bags",
                        bran_in - bran_out),
        ])
        for row in rows[-13:]:
            row["month"] = _key
            row["basis"] = "month_activity"
    return rows


def month_location_totals(month):
    out = {}
    for row in month_location_rows(month):
        out.setdefault(row["key"], {})[row["material"]] = row
    return out


def month_money(month, role=None, user=None):
    """That month's recorded sales/money/owed figures (zero when the
    month has no records). Same keys the dashboard cards read."""
    from .request_cache import memo as _memo
    return _memo(("month_money", month, role,
                  getattr(user, "pk", None)),
                 lambda: _month_money_impl(month, role, user))


def _month_money_impl(month, role=None, user=None):
    bounds = parse(month)
    start, end, _key = bounds
    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    Direct = _m("sales.DirectSalePayment")
    CustPay = _m("commerce.ReportedCustomerPayment")
    Money = _m("commerce.MoneyHandover")
    Receipt = _m("commerce.MoneyHandoverReceipt")
    BranSale = _m("production.BrandSale")
    WhPay = _m("api_v1.WarehousePayment")
    own = {}
    if role == "sales_manager" and user is not None:
        own = {"recorded_by_id": user.pk}
    by_mat = {}
    for mat in MATERIALS:
        direct = _sum(Direct, "expected_company_amount", start, end,
                      "material_type", mat,
                      status__in=("completed", "confirmed"))
        manager = _sum(Reported, "expected_company_amount", start, end,
                       "material", mat, **own) \
            + _sum(Team, "net_due_to_company", start, end,
                   "material_type", mat, is_corrected=False, **own)
        by_mat[mat] = {"direct": direct, "manager": manager,
                       "total": direct + manager}
    # One sales basis everywhere (2026-12-30g): direct completed/
    # confirmed + reported + team (not corrected) + warehouse
    # results; amount also + bran money received. Bran bags are
    # never counted as packs. Own-scope (SM) excludes warehouse/
    # bran, which are not the SM's sales.
    _wh_packs = _wh_amount = _bran_received = _bran_bags = Decimal("0")
    if not own:
        if WhPay is not None:
            for _amt, _sold, _price in WhPay.objects.filter(
                    date__gte=start, date__lte=end).values_list(
                    "amount", "sold_packs", "unit_price"):
                _wh_amount += _dec(_amt)
                _wh_packs += (_dec(_sold) if _sold is not None else
                              (_dec(_amt) / _dec(_price)
                               if _dec(_price) else Decimal("0")))
        _bran_received = _sum(BranSale, "amount_cash", start, end) \
            + _sum(BranSale, "amount_transfer", start, end)
        _bran_bags = _sum(BranSale, "qty_sacks", start, end)
    sales_packs = _sum(Reported, "packs", start, end, **own) \
        + _sum(Team, "qty_sold", start, end, is_corrected=False, **own) \
        + _sum(Direct, "qty_sold", start, end,
               status__in=("completed", "confirmed")) + _wh_packs
    sales_amount = _sum(Reported, "total", start, end, **own) \
        + _sum(Team, "gross_value", start, end, is_corrected=False,
               **own) \
        + _sum(Direct, "total_sale_value", start, end,
               status__in=("completed", "confirmed")) \
        + _wh_amount + _bran_received
    customer_owed = _sum(Reported, "total", start, end, **own) \
        - _sum(CustPay, "amount", start, end, **own) \
        + _sum(Direct, "balance", start, end,
               status__in=("completed", "confirmed"))
    # Money the MD accepted in that month, by recorded source.
    md_received = {}
    for source in ("direct_sales", "sales_manager_money", "bran_money",
                   ""):
        total = Decimal("0")
        if Receipt is not None:
            total = _dec(Receipt.objects.filter(
                handover__route="gm_to_md", handover__source=source,
                handover__date__gte=start, handover__date__lte=end,
            ).exclude(corrections__status="approved").aggregate(
                t=Sum("amount"))["t"])
        md_received[source] = total
    bran_money = _sum(BranSale, "amount_cash", start, end) \
        + _sum(BranSale, "amount_transfer", start, end)
    expected = sum((v["total"] for v in by_mat.values()), Decimal("0"))
    # Owed to company is the one source (2026-12-31): outstanding
    # at month end, three components summing to the total. The
    # month-activity sales/money figures above stay as they are.
    from .aggregates import owed_to_company as _owed_fn
    _owed = _owed_fn(month=month)
    owed_sm = _dec(_owed["with_sales_managers"])
    owed_direct = _dec(_owed["direct_owing"])
    owed_total = _dec(_owed["owed_total"])
    money_sent = _sum(Money, "amount", start, end,
                      status__in=("pending", "confirmed", "review"))
    money_received = Decimal("0")
    if Receipt is not None:
        money_received = _dec(Receipt.objects.filter(
            handover__date__gte=start, handover__date__lte=end,
        ).exclude(corrections__status="approved").aggregate(
            t=Sum("amount"))["t"])
    commission = {}
    for mat in MATERIALS:
        commission[mat] = _sum(Reported, "commission_amount", start,
                               end, "material", mat, **own) \
            + _sum(Team, "commission_amount", start, end,
                   "material_type", mat, is_corrected=False, **own)
    return {
        "month": _key, "by_material": by_mat,
        "sales_packs": sales_packs, "sales_amount": sales_amount,
        "warehouse_packs_sold": _wh_packs,
        "warehouse_amount": _wh_amount,
        "bran_received": _bran_received, "bran_bags_sold": _bran_bags,
        "sales_basis": ("Direct completed/confirmed + reported + "
                        "team not corrected + warehouse results; "
                        "amount + bran money received (bran bags "
                        "separate, not packs)."),
        "customer_owed": customer_owed,
        "expected_total": expected,
        "owed_with_sales_managers": owed_sm,
        "owed_direct": owed_direct,
        "owed_warehouses": _dec(_owed["with_warehouses"]),
        "owed_general_manager": _dec(_owed["with_general_manager"]),
        "owed_gm_not_yet_sent_to_md":
            _dec(_owed["gm_not_yet_sent_to_md"]),
        "owed_to_company": _owed,
        "owed_total": owed_total,
        "bran_money": bran_money,
        "md_received": md_received,
        "money_sent": money_sent, "money_received": money_received,
        "commission_by_material": commission,
    }


def snapshot_balances(month, which="opening"):
    """Flat {balance_key: {material: total}} from the month-end
    snapshot, or None when no snapshot exists (unknown, not zero).

    ``opening`` for month M is the snapshot stored when M-1 closed
    (carried into M); ``closing`` for M is the snapshot stored when
    M itself closed."""
    from .changes_20261230 import shift_month
    Summary = _m("api_v1.MonthlySummary")
    if Summary is None or not is_valid(month):
        return None
    target = shift_month(month, -1) if which == "opening" else month
    obj = Summary.objects.filter(month=target).first()
    if obj is None:
        return None
    opening = obj.opening or {}
    rows = opening.get("stock_by_location") or []
    out = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("key"):
                out.setdefault(row["key"], {})[row.get("material")] = \
                    row.get("total")
    return {"month": month, "snapshot_month": target,
            "balances": out, "opening": opening}
