"""Computed aggregates (v2 G3): real figures from bound records.

Every figure is traceable to records; no profit/margin anywhere.
Balances are arithmetic over recorded movements and can go negative if
history is incomplete — that is shown honestly with a `basis` note,
never clamped or invented.
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.apps import apps
from django.db.models import Count, Sum
from django.utils import timezone

from .request_cache import memo as _memo

# One sales basis everywhere (2026-12-30g): direct sales count only
# when completed/confirmed (legacy pending/rejected rows are not
# sales); team results count only when not corrected; warehouse
# sales are money/packs recorded on warehouse results; bran counts
# as money received, with bags separate (never as packs).
DIRECT_SALE_STATUSES = ("completed", "confirmed")
SALES_BASIS = ("Direct completed/confirmed + reported + team "
               "(not corrected) + warehouse results; amount also "
               "includes bran money received. Bran bags are "
               "separate and never counted as packs.")


def _period_flt(start, end):
    flt = {}
    if start:
        flt["date__gte"] = start
    if end:
        flt["date__lte"] = end
    return flt


def _warehouse_period(start, end):
    """(packs_sold, amount) recorded on warehouse results."""
    WP = _m("api_v1.WarehousePayment")
    packs = amount = Decimal("0")
    if WP is not None:
        for amt, sold, price in WP.objects.filter(
                **_period_flt(start, end)).values_list(
                "amount", "sold_packs", "unit_price"):
            amount += _dec(amt)
            packs += (_dec(sold) if sold is not None else
                      (_dec(amt) / _dec(price)
                       if _dec(price) else Decimal("0")))
    return packs, amount


def _bran_period(start, end):
    """(bags_sold, money_received) for bran in a period."""
    Bran = _m("production.BrandSale")
    flt = _period_flt(start, end)
    bags = _sum(Bran, "qty_sacks", **flt)
    received = _sum(Bran, "amount_cash", **flt) + _sum(
        Bran, "amount_transfer", **flt)
    return bags, received


def _m(label):
    try:
        return apps.get_model(label)
    except (LookupError, ValueError):
        return None


def _sum(model, field, **flt):
    if model is None:
        return Decimal("0")
    try:
        v = model.objects.filter(**flt).aggregate(t=Sum(field))["t"]
    except Exception:
        return Decimal("0")
    return Decimal(str(v or 0))


def _count(model, **flt):
    if model is None:
        return 0
    try:
        return model.objects.filter(**flt).count()
    except Exception:
        return 0


def _s(v):
    return format(Decimal(str(v or 0)).quantize(Decimal("0.01")), "f")


def _by_material(model, field, mat_field="material", **flt):
    out = {}
    if model is None:
        return out
    try:
        for row in model.objects.filter(**flt).values(mat_field).annotate(t=Sum(field)):
            out[row[mat_field] or "unknown"] = _s(row["t"])
    except Exception:
        pass
    return out


def stock_balances(role=None, user=None, path=None, month=None):
    return _memo(("agg", "stock_balances",
                  (role, getattr(user, "pk", None), path, month)),
                 lambda: _stock_balances_impl(role, user, path, month))


def _stock_balances_impl(role=None, user=None, path=None, month=None):
    """One balance truth: balances are the custody tables (same rows
    custody/me and stock-by-location show), maize/wheat separate,
    each with available/pending/total. Movement sums are kept only
    as history fields (received/issued/produced), never as balance."""
    from .balances import location_totals, stock_by_location
    from .month_scope import is_past_month, month_location_rows, \
        month_location_totals, parse as _parse_month
    _month = month if is_past_month(month) else None
    Raw = _m("procurement.RawMaterialReceipt")
    Job = _m("bag_stock.CleaningJob")
    Milling = _m("bag_stock.MillingRecord")
    Packaging = _m("bag_stock.PackagingRecord")
    loc = month_location_totals(_month) if _month else location_totals()
    _bounds = _parse_month(_month) if _month else None
    _date_flt = ({"date__gte": _bounds[0], "date__lte": _bounds[1]}
                 if _bounds else {})

    def rows_for(*keys):
        return [loc[k][m] for k in keys for m in ("wheat", "maize")
                if k in loc and m in loc[k]]

    def section(balance_key, unit, extra=None):
        rows = rows_for(balance_key)
        total = sum((_dec(r["total"]) for r in rows), Decimal("0"))
        pending = sum((_dec(r["pending"]) for r in rows), Decimal("0"))
        out = {"balance": _s(total), "available": _s(total - pending),
               "pending": _s(pending), "total": _s(total), "unit": unit,
               "balances": rows,
               "by_material": {r["material"]: r for r in rows}}
        out.update(extra or {})
        return out

    raw_in = _sum(Raw, "num_bags", **_date_flt)
    to_cleaning = _sum(Job, "issued_bags", **_date_flt)
    sections = {
        "basis": "Custody balances (one truth): total = available + "
                 "pending sent waiting acceptance. Maize/wheat separate.",
        "raw_store": section("raw_store_bags", "bags", {
            "bags_received": _s(raw_in),
            "bags_issued_to_cleaning": _s(to_cleaning),
            "by_material_received": _by_material(
                Raw, "num_bags", "material_type", **_date_flt)}),
        "clean_store": section("clean_store_bags", "bags", {
            "cleaning_jobs_open": _count(Job, status="in_progress",
                                        **_date_flt),
            "balances": rows_for("clean_store_bags", "cleaning_bags",
                                 "waiting_for_production_bags")}),
        "production": section("production_bags", "bags", {
            "powder_kg_produced": _s(_sum(Milling, "powder_kg",
                                          **_date_flt)),
            "packs_produced": _s(_sum(Packaging, "packs",
                                      **_date_flt)),
            "balances": rows_for("production_bags", "milled_flour",
                                 "production_packs")}),
        "finished_store": section("finished_store_packs", "packs"),
        "sales_manager": section("sales_packs", "packs", {
            "balances": rows_for("sales_packs", "team_packs")}),
        "general_manager": section("gm_packs", "packs"),
        "bran": section("bran_bags", "bags"),
    }
    # Back-compat balance keys, now the same custody figures.
    sections["raw_store"]["balance_bags"] = sections["raw_store"]["total"]
    sections["clean_store"]["balance_bags"] = \
        sections["clean_store"]["total"]
    sections["production"]["balance_bags"] = \
        sections["production"]["total"]
    _flour = rows_for("milled_flour")
    sections["production"]["powder_balance_kg"] = _s(sum(
        (_dec(r["total"]) for r in _flour), Decimal("0")))
    sections["production"]["flour_kg"] = \
        sections["production"]["powder_balance_kg"]
    sections["production"]["finished_balance_packs"] = _s(sum(
        (_dec(r["total"]) for r in rows_for("production_packs")),
        Decimal("0")))
    sections["finished_store"]["balance_packs"] = \
        sections["finished_store"]["total"]
    sections["sales_manager"]["balance_packs"] = \
        sections["sales_manager"]["total"]
    sections["bran"]["balance_bags"] = sections["bran"]["total"]
    sections["bran"]["bran_in_store"] = sections["bran"]["total"]
    if role == "sales_manager" and user is not None and not _month:
        from .balances import balance_row
        Stock = _m("bag_stock.SalesManagerStock")
        rows = []
        for mat in ("wheat", "maize"):
            packs = _sum(Stock, "packs", officer_id=user.pk, material=mat)
            rows.append(balance_row(
                "packs_in_hand", f"Packs {mat.title()}", mat, "packs",
                packs, pack_size_kg=10))
        total = sum((_dec(r["total"]) for r in rows), Decimal("0"))
        sections["sales_manager"] = {
            "balance": _s(total), "available": _s(total),
            "pending": "0.00", "total": _s(total), "unit": "packs",
            "balance_packs": _s(total), "balances": rows,
            "by_material": {r["material"]: r for r in rows}}
    _path_sections = {
        "/api/v1/stock/raw-materials/": ("raw_store", "clean_store", "bran"),
        "/api/v1/stock/production/": ("production",),
        "/api/v1/stock/finished/": ("finished_store",),
        "/api/v1/stock/sales-manager/": ("sales_manager",),
        "/api/v1/stock/general-manager/": None,
    }
    _role_sections = {
        "raw_store": ("raw_store", "clean_store", "bran"),
        "production": ("production",),
        "finished_store": ("finished_store", "bran"),
        "sales_manager": ("sales_manager",),
        "gm": None, "md": None,
    }
    allowed = _role_sections.get(role, ()) if role else None
    if path in _path_sections and _path_sections[path] is not None:
        allowed = tuple(k for k in _path_sections[path]
                        if allowed is None or k in allowed)
    locations = month_location_rows(_month) if _month \
        else stock_by_location()
    if role == "production":
        locations = [r for r in locations if r["key"] != "bran_bags"]
    if _month:
        sections["month"] = _month
        sections["month_basis"] = "month_activity"
    if allowed is None:
        return {**sections, "stock_by_location": locations,
                "balances": locations}
    return {"basis": sections["basis"],
            "month": _month,
            "month_basis": ("month_activity" if _month else "current"),
            **{k: sections[k] for k in allowed if k in sections},
            "stock_by_location": locations, "balances": locations}


def _month_money_summary(role, user, month):
    """Money summary for a past month: that month's recorded amounts
    only (zero when none), same shape as the current summary."""
    from .month_scope import month_money, parse as _pm
    start, end, _key = _pm(month)
    money = month_money(month, role, user)
    Handover = _m("commerce.MoneyHandover")
    Reported = _m("commerce.ReportedSale")
    CustPay = _m("commerce.ReportedCustomerPayment")
    flt = {"date__gte": start, "date__lte": end}
    own = ({"recorded_by_id": user.pk}
           if role == "sales_manager" and user is not None else {})
    sent_flt = dict(flt, status__in=("pending", "confirmed", "review"))
    if role == "sales_manager" and user is not None:
        sent_flt["sender_id"] = user.pk
    rep_total = _sum(Reported, "total", **flt, **own)
    cust_paid = _sum(CustPay, "amount", **flt, **own)
    return {
        "month": _key, "month_basis": "month_activity",
        "money_handovers": {
            "sent_total": _s(_sum(Handover, "amount", **sent_flt)),
            "receipts_total": _s(money["money_received"]),
            "outstanding": _s(_sum(Handover, "amount", **sent_flt)
                              - money["money_received"]),
            "pending_count": _count(Handover, status="pending",
                                    **flt),
            "confirmed_count": _count(Handover, status="confirmed",
                                      **flt),
            "review_count": _count(Handover, status="review", **flt),
            "returned_count": _count(Handover, status="returned",
                                     **flt),
            "sales_to_gm_total": _s(_sum(
                Handover, "amount", route="sales_to_gm", **flt)),
            "gm_to_md_total": _s(_sum(
                Handover, "amount", route="gm_to_md", **flt)),
        },
        "reported_sales": {
            "total": _s(rep_total),
            "customer_payments": _s(cust_paid),
            "outstanding": _s(rep_total - cust_paid)},
        "team_sales": {
            "gross_value": _s(_sum(
                _m("sales.SalesResult"), "gross_value",
                is_corrected=False, **flt, **own)),
            "commission_retained": _s(sum(
                money["commission_by_material"].values(),
                Decimal("0"))),
            "company_due": _s(sum(
                (money["by_material"][m]["manager"]
                 for m in ("maize", "wheat")), Decimal("0"))),
            "amount_received": _s(_sum(
                _m("sales.SalesResult"), "amount_returned",
                is_corrected=False, **flt, **own))},
        # Owed to company: one source, outstanding at month end;
        # components sum to the total (2026-12-31).
        "owed_to_company": owed_to_company(month=month),
        "with_sales_managers":
            owed_to_company(month=month)["with_sales_managers"],
        "with_warehouses":
            owed_to_company(month=month)["with_warehouses"],
        "warehouse_outstanding":
            owed_to_company(month=month)["warehouse_outstanding"],
        "with_general_manager":
            owed_to_company(month=month)["with_general_manager"],
        "gm_not_yet_sent_to_md":
            owed_to_company(month=month)["gm_not_yet_sent_to_md"],
        "gm_to_md_pending":
            owed_to_company(month=month)["gm_to_md_pending"],
        "bran_not_yet_sent_to_md":
            owed_to_company(month=month)["bran_not_yet_sent_to_md"],
        "with_customers":
            owed_to_company(month=month)["with_customers"],
        "owed_total": owed_to_company(month=month)["owed_total"],
        "owed_to_company_total":
            owed_to_company(month=month)["owed_to_company_total"],
        "customer_owed_total":
            owed_to_company(month=month)["customer_owed_total"],
        "sales_amount": _s(money["sales_amount"]),
        "sales_packs": _s(money["sales_packs"]),
    }


def money_summary(role=None, user=None, month=None):
    return _memo(("agg", "money_summary",
                  (role, getattr(user, "pk", None), month)),
                 lambda: _money_summary_impl(role, user, month))


def _money_summary_impl(role=None, user=None, month=None):
    from .month_scope import is_past_month
    if is_past_month(month):
        return _month_money_summary(role, user, month)
    Handover = _m("commerce.MoneyHandover"); Receipt = _m("commerce.MoneyHandoverReceipt")
    Reported = _m("commerce.ReportedSale"); CustPay = _m("commerce.ReportedCustomerPayment")
    Direct = _m("sales.DirectSalePayment"); Expense = _m("pricing.OperationalExpense")
    sent = _sum(Handover, "amount", status__in=("pending", "confirmed", "review"))
    received = _sum(Receipt, "amount")
    rep_total = _sum(Reported, "total"); cust_paid = _sum(CustPay, "amount")
    if role == "sales_manager" and user is not None:
        _uid = user.pk
        return {
            "money_handovers": {
                "sent_total": _s(_sum(Handover, "amount", sender_id=_uid,
                                      status__in=("pending", "confirmed", "review"))),
                "receipts_total": _s(_sum(Receipt, "amount",
                                          handover__sender_id=_uid)),
                "outstanding": _s(_sum(Handover, "amount", sender_id=_uid,
                                       status__in=("pending", "confirmed", "review"))
                                  - _sum(Receipt, "amount",
                                         handover__sender_id=_uid)),
                "pending_count": _count(Handover, sender_id=_uid, status="pending"),
                "confirmed_count": _count(Handover, sender_id=_uid, status="confirmed"),
                "review_count": _count(Handover, sender_id=_uid, status="review"),
                "returned_count": _count(Handover, sender_id=_uid, status="returned"),
                "sales_to_gm_total": _s(_sum(Handover, "amount", sender_id=_uid,
                                             route="sales_to_gm")),
                "gm_to_md_total": "0.00",
            },
            "reported_sales": {
                "total": _s(_sum(Reported, "total", recorded_by_id=_uid)),
                "customer_payments": _s(_sum(CustPay, "amount",
                                             recorded_by_id=_uid)),
                "outstanding": _s(_sum(Reported, "total", recorded_by_id=_uid)
                                  - _sum(CustPay, "amount",
                                         recorded_by_id=_uid))},
            "team_sales": {
                "gross_value": _s(_sum(_m("sales.SalesResult"), "gross_value",
                                       recorded_by_id=_uid, is_corrected=False)),
                "commission_retained": _s(_sum(_m("sales.SalesResult"),
                                               "commission_amount",
                                               recorded_by_id=_uid,
                                               is_corrected=False)),
                "company_due": _s(_sum(_m("sales.SalesResult"),
                                       "net_due_to_company",
                                       recorded_by_id=_uid, is_corrected=False)),
                "amount_received": _s(_sum(_m("sales.SalesResult"),
                                           "amount_returned",
                                           recorded_by_id=_uid,
                                           is_corrected=False))},
        }
    if role in ("raw_store", "production", "finished_store"):
        return {}
    return {
        "money_handovers": {
            "sent_total": _s(sent), "receipts_total": _s(received),
            "outstanding": _s(sent - received),
            "pending_count": _count(Handover, status="pending"),
            "confirmed_count": _count(Handover, status="confirmed"),
            "review_count": _count(Handover, status="review"),
            "returned_count": _count(Handover, status="returned"),
            "sales_to_gm_total": _s(_sum(Handover, "amount", route="sales_to_gm")),
            "gm_to_md_total": _s(_sum(Handover, "amount", route="gm_to_md")),
        },
        "reported_sales": {"total": _s(rep_total), "customer_payments": _s(cust_paid),
                           "outstanding": _s(rep_total - cust_paid)},
        "team_sales": {
            "gross_value": _s(_sum(_m("sales.SalesResult"),
                                   "gross_value", is_corrected=False)),
            "commission_retained": _s(_sum(
                _m("sales.SalesResult"), "commission_amount",
                is_corrected=False)),
            "company_due": _s(_sum(_m("sales.SalesResult"),
                                   "net_due_to_company",
                                   is_corrected=False)),
            "amount_received": _s(_sum(_m("sales.SalesResult"),
                                       "amount_returned",
                                       is_corrected=False)),
        },
        "owed_to_company": owed_to_company(),
        "owed_total": owed_to_company()["owed_total"],
        "owed_to_company_total":
            owed_to_company()["owed_to_company_total"],
        "total_owed": owed_to_company()["total_owed"],
        "with_sales_managers": owed_to_company()["with_sales_managers"],
        "with_warehouses": owed_to_company()["with_warehouses"],
        "warehouse_outstanding":
            owed_to_company()["warehouse_outstanding"],
        "with_general_manager":
            owed_to_company()["with_general_manager"],
        "gm_not_yet_sent_to_md":
            owed_to_company()["gm_not_yet_sent_to_md"],
        "gm_to_md_pending": owed_to_company()["gm_to_md_pending"],
        "bran_not_yet_sent_to_md":
            owed_to_company()["bran_not_yet_sent_to_md"],
        "with_customers": owed_to_company()["with_customers"],
        "customer_owed_total":
            owed_to_company()["customer_owed_total"],
        "direct_sales": {"total_value": _s(_sum(
                             Direct, "total_sale_value",
                             status__in=DIRECT_SALE_STATUSES)),
                         "balance_owed": _s(_sum(
                             Direct, "balance",
                             status__in=DIRECT_SALE_STATUSES)),
                         "outstanding_balance": _s(_sum(
                             Direct, "balance",
                             status__in=DIRECT_SALE_STATUSES)),
                         "completed_count": _count(
                             Direct, status__in=DIRECT_SALE_STATUSES),
                         "partial_count": _count(
                             Direct, balance__gt=0,
                             status__in=DIRECT_SALE_STATUSES)},
        # GM expenses forbidden completely (2026-12-30d): no expense
        # figures in the GM money summary either.
        # Complete on record: nothing pending, ever (keys kept at
        # zero for older app builds).
        "expenses": (None if role == "gm" else
                     {"approved_total": _s(_sum(Expense, "amount",
                                                 status__in=("approved", "pending"))),
                      "pending_total": "0.00",
                      "pending_count": 0}),
    }


def customer_balances(role=None, user=None):
    return _memo(("agg", "customer_balances", (role, getattr(user,'pk',None))),
                 lambda: _customer_balances_impl(role, user))


def _customer_balances_impl(role=None, user=None):
    """Per-buyer balance from reported sales minus customer payments,
    plus direct-sale balances. Matched to customer records by name."""
    from .models import ApiRecord
    Reported = _m("commerce.ReportedSale"); CustPay = _m("commerce.ReportedCustomerPayment")
    Direct = _m("sales.DirectSalePayment")
    sales_by_buyer = defaultdict(Decimal); paid_by_sale = {}
    if CustPay is not None:
        for row in CustPay.objects.values("sale_id").annotate(t=Sum("amount")):
            paid_by_sale[row["sale_id"]] = Decimal(str(row["t"] or 0))
    outstanding_by_buyer = defaultdict(Decimal); total_by_buyer = defaultdict(Decimal)
    since_by_buyer = {}; via_by_buyer = {}; loc_by_buyer = {}
    if Reported is not None:
        _qs = Reported.objects.all()
        if role == "sales_manager" and user is not None:
            _qs = _qs.filter(recorded_by_id=user.pk)
        for sale in _qs[:5000]:
            buyer = (sale.buyer or "").strip() or "(no buyer name)"
            total_by_buyer[buyer] += Decimal(str(sale.total or 0))
            _owed = Decimal(str(sale.total or 0)) - paid_by_sale.get(sale.pk, Decimal("0"))
            outstanding_by_buyer[buyer] += _owed
            if _owed > 0 and sale.date and (buyer not in since_by_buyer
                                            or sale.date < since_by_buyer[buyer]):
                since_by_buyer[buyer] = sale.date
            if sale.recorded_by_id and buyer not in via_by_buyer:
                _u = _m("accounts.User")
                _uu = _u.objects.filter(pk=sale.recorded_by_id).first() if _u else None
                via_by_buyer[buyer] = ((getattr(_uu, "full_name", "") or _uu.username)
                                       if _uu else "")
    direct_by_buyer = defaultdict(Decimal)
    if Direct is not None and role in (None, "gm", "md"):
        for row in Direct.objects.filter(
                status__in=DIRECT_SALE_STATUSES).values(
                "buyer_name").annotate(t=Sum("balance")):
            direct_by_buyer[(row["buyer_name"] or "").strip() or "(no buyer name)"] += Decimal(str(row["t"] or 0))
        for _d in Direct.objects.filter(
                balance__gt=0,
                status__in=DIRECT_SALE_STATUSES).order_by("date")[:5000]:
            _b = (_d.buyer_name or "").strip() or "(no buyer name)"
            if _d.date and (_b not in since_by_buyer or _d.date < since_by_buyer[_b]):
                since_by_buyer[_b] = _d.date
            if getattr(_d, "customer_location", "") and _b not in loc_by_buyer:
                loc_by_buyer[_b] = _d.customer_location
    customers = []
    seen = set()
    for rec in ApiRecord.objects.filter(kind="customers")[:1000]:
        p = rec.payload or {}; name = str(p.get("name") or "").strip()
        seen.add(name)
        out = outstanding_by_buyer.get(name, Decimal("0")) + direct_by_buyer.get(name, Decimal("0"))
        _since = since_by_buyer.get(name)
        customers.append({"customer_id": rec.pk, "id": rec.pk, "name": name,
                          "phone": p.get("phone", ""),
                          "location": p.get("location") or p.get("area") or loc_by_buyer.get(name, ""),
                          "area": p.get("area") or p.get("location") or loc_by_buyer.get(name, ""),
                          "since": _since.isoformat() if _since else None,
                          "oldest_date": _since.isoformat() if _since else None,
                          "oldest_days": (max(0, (timezone.localdate() - _since).days)
                                          if _since else None),
                          "sales_manager_name": via_by_buyer.get(name, ""),
                          "via": via_by_buyer.get(name, ""),
                          "sales_total": _s(total_by_buyer.get(name, Decimal("0"))),
                          "outstanding_balance": _s(out)})
    for name in sorted(set(outstanding_by_buyer) | set(direct_by_buyer)):
        if name not in seen:
            out = outstanding_by_buyer.get(name, Decimal("0")) + direct_by_buyer.get(name, Decimal("0"))
            if out or total_by_buyer.get(name):
                _since = since_by_buyer.get(name)
                customers.append({"customer_id": None, "id": None, "name": name,
                                  "phone": "", "location": loc_by_buyer.get(name, ""),
                                  "area": loc_by_buyer.get(name, ""),
                                  "since": _since.isoformat() if _since else None,
                                  "oldest_date": _since.isoformat() if _since else None,
                                  "oldest_days": (max(0, (timezone.localdate() - _since).days)
                                                  if _since else None),
                                  "sales_manager_name": via_by_buyer.get(name, ""),
                                  "via": via_by_buyer.get(name, ""),
                                  "sales_total": _s(total_by_buyer.get(name, Decimal("0"))),
                                  "outstanding_balance": _s(out)})
    if role in ("raw_store", "production", "finished_store"):
        for c in customers:
            c.pop("sales_total", None); c.pop("outstanding_balance", None)
        return {"customers": customers,
                "basis": "Customer names only for this role."}
    total_out = sum((Decimal(c["outstanding_balance"]) for c in customers), Decimal("0"))
    return {"customers": customers, "total_outstanding": _s(total_out),
            "basis": "Reported sales total minus customer payments, plus direct-sale balance, matched by buyer name."}


def aged_handovers(role=None, user=None):
    return _memo(("agg", "aged_handovers", (role, getattr(user,'pk',None))),
                 lambda: _aged_handovers_impl(role, user))


def _aged_handovers_impl(role=None, user=None):
    today = timezone.localdate()
    specs = [
        ("production_handovers", "bag_stock.ProductionTransfer", ("pending",)),
        ("finished_handovers", "bag_stock.FinishedHandover", ("pending", "partial", "disputed")),
        ("sales_handovers", "bag_stock.SalesGoodsHandover", ("pending", "disputed")),
        ("money_handovers", "commerce.MoneyHandover", ("pending", "review")),
        ("warehouse_deliveries", "finished_store.WarehouseDelivery", ("pending",)),
        ("cleaning_jobs_open", "bag_stock.CleaningJob", ("in_progress", "needs_review")),
        ("bran_collections", "api_v1.BranCollection", ("pending_gm",)),
        ("corrections", "api_v1.RecordCorrection", ("pending",)),
    ]
    buckets = {"0_1_days": 0, "2_3_days": 0, "4_7_days": 0, "over_7_days": 0}
    detail = {}
    for name, label, statuses in specs:
        model = _m(label); items = []
        if model is not None:
            try:
                qs = model.objects.filter(status__in=statuses).order_by("pk")[:500]
            except Exception:
                qs = []
            for obj in qs:
                if role not in (None, "md", "gm") and user is not None:
                    _parties = {getattr(obj, a, None) for a in
                                ("sent_by_id", "sender_id", "recipient_id",
                                 "recorded_by_id", "issued_by_id",
                                 "requested_by_id", "officer_id", "owner_id")}
                    _reviewer = {"warehouse_deliveries": "gm",
                                 "bran_collections": "gm",
                                 "corrections": "md"}.get(name)
                    if user.pk not in _parties and role != _reviewer:
                        continue
                d = getattr(obj, "date", None) or (obj.created_at.date() if getattr(obj, "created_at", None) else today)
                age = max(0, (today - d).days)
                key = "0_1_days" if age <= 1 else "2_3_days" if age <= 3 else "4_7_days" if age <= 7 else "over_7_days"
                buckets[key] += 1
                items.append({"id": obj.pk, "status": getattr(obj, "status", ""),
                              "date": d.isoformat(), "age_days": age})
        detail[name] = {"count": len(items), "items": items[:50]}
    _aged_days = 2
    try:
        from .models import ApiRecord as _AR
        _rec = _AR.objects.filter(kind="credit-limits").order_by("-id").first()
        if _rec and (_rec.payload or {}).get("aged_days") not in (None, ""):
            _aged_days = int(float(str(_rec.payload["aged_days"])))
    except Exception:
        pass
    _aged_total = sum(1 for _d in detail.values()
                      for _i in _d["items"] if _i["age_days"] >= _aged_days)
    return {"buckets": buckets, "by_type": detail,
            "aged_days": _aged_days, "aged_total": _aged_total,
            "total_waiting": sum(buckets.values())}


def oversight_counts(role=None, user=None):
    return _memo(("agg", "oversight_counts", (role, getattr(user,'pk',None))),
                 lambda: _oversight_counts_impl(role, user))


def _oversight_counts_impl(role=None, user=None):
    from .models import ApiRecord, CommissionStatementRecord
    aged = aged_handovers(role, user)
    return {
        "waiting_total": aged["total_waiting"], "aged_buckets": aged["buckets"],
        "stock_adjustments_pending": ApiRecord.objects.filter(
            kind="stock-adjustments", status__in=("recorded", "pending", "needs_review")).count(),
        "corrections_pending": _count(_m("api_v1.RecordCorrection"), status="pending"),
        # History only: commission is retained at sale, nothing payable.
        "commission_statements_pending": CommissionStatementRecord.objects.filter(status="pending").count(),
        "target_rewards_pending": _count(_m("pricing.SalesTarget"),
                                         reward_status="pending",
                                         target_hit_at__isnull=False),
        "commission_statements_approved_unpaid": CommissionStatementRecord.objects.filter(status="approved").count(),
        "milling_waiting_review": _count(_m("bag_stock.MillingRecord"), review_status="needs_review"),
        "packaging_waiting_review": 0,  # packaging tier removed: always normal
        "money": money_summary(role, user),
        "stock": stock_balances(role, user),
    }


# --------------------------------------- pass3 additive fields ----
# Hero chain / SM liability / MD totals / balance captions (app
# 1.0.34 gaps). Custody holdings are the source: pending handovers
# have not moved stock, so they stay in the sender's stage until
# accepted (transit bags stay in "clean"). Prices are MD-set
# PriceConfig only -- never a sale-price fallback, never invented;
# a missing MD price yields null, not a guess. Decimal strings.

def _dec(v):
    try:
        d = Decimal(str(v or 0))
    except Exception:
        return Decimal("0")
    return d if d.is_finite() else Decimal("0")


def _mat_totals(model, field, mat_field="material", **flt):
    return {m: _sum(model, field, **{**flt, mat_field: m})
            for m in ("maize", "wheat")}


def _add_mat(a, b):
    return {m: a.get(m, Decimal("0")) + b.get(m, Decimal("0"))
            for m in ("maize", "wheat")}


def _team_goods():
    try:
        from .team_sales import all_team_goods
        goods = all_team_goods()
        return {m: _dec(goods.get(m)) for m in ("maize", "wheat")}
    except Exception:
        return {"maize": Decimal("0"), "wheat": Decimal("0")}


def _warehouse_totals():
    """Packs actually received at warehouse (shortage excluded)."""
    Del = _m("finished_store.WarehouseDelivery")
    out = {"maize": Decimal("0"), "wheat": Decimal("0")}
    if Del is None:
        return out
    for o in Del.objects.filter(status__in=(
            "accepted", "partial", "closed_with_shortage",
            "shortage_waiting_md")):
        qty = o.received_quantity or (
            o.quantity if o.status == "accepted" else 0)
        if o.material_type in out:
            out[o.material_type] += _dec(qty)
    return out


def _warehouse_pending():
    Del = _m("finished_store.WarehouseDelivery")
    out = {"maize": Decimal("0"), "wheat": Decimal("0")}
    if Del is None:
        return out
    for o in Del.objects.filter(status__in=("pending", "partial")):
        left = max((o.quantity or 0) - (o.received_quantity or 0)
                   - (o.shortage_qty or 0), 0)
        if o.material_type in out:
            out[o.material_type] += _dec(left)
    return out


def _sales_stage(stage, from_loc, role, user, month_loc=False):
    """Sales stage = sales-manager packs + team packs. For the
    sales manager's own dashboard it is THEIR packs + THEIR team
    (the detail they tap), not the whole factory's."""
    if role == "sales_manager" and user is not None and not month_loc:
        Stock = _m("bag_stock.SalesManagerStock")
        totals = _mat_totals(Stock, "packs", officer_id=user.pk)
        try:
            from .team_sales import team_goods_for_sm
            team = {m: _dec(team_goods_for_sm(user.pk).get(m))
                    for m in ("maize", "wheat")}
        except Exception:
            team = {"maize": Decimal("0"), "wheat": Decimal("0")}
        return stage("sales", "Sales", "packs",
                     _add_mat(totals, team), team)
    # Factory chain stage: SM + team + GM officer packs, with the
    # split carried separately (location sales_packs itself is
    # Sales Managers only; GM is gm_packs).
    sm = from_loc("sales_packs")[0]
    team = from_loc("team_packs")[0]
    gm = from_loc("gm_packs")[0]
    out = stage("sales", "Sales", "packs",
                _add_mat(_add_mat(sm, team), gm),
                from_loc("team_packs")[1])
    out["sales_manager_packs"] = _s(sm["maize"] + sm["wheat"])
    out["team_packs"] = _s(team["maize"] + team["wheat"])
    out["gm_packs"] = _s(gm["maize"] + gm["wheat"])
    out["basis"] = ("Sales Managers + team + GM officer packs; "
                    "split in sales_manager_packs/team_packs/"
                    "gm_packs.")
    return out


def _hero_chain(role, user, include_with_cleaners=False, loc=None):
    """Factory chain from the one balance service: raw -> clean ->
    production bags -> mill (flour kg) -> pack -> finished store ->
    sales -> warehouse, plus bran. Every stage carries maize/wheat
    available/pending/total; zero is 0.00, never a dash."""
    from .balances import location_totals
    _month_loc = loc is not None
    loc = loc if loc is not None else location_totals()
    BagPos = _m("bag_stock.BagPosition")
    WarehouseDel = _m("finished_store.WarehouseDelivery")

    def stage(name, label, unit, totals, pending=None):
        pending = pending or {"maize": Decimal("0"), "wheat": Decimal("0")}
        out = {"stage": name, "label": label,
               "maize": _s(totals["maize"]), "wheat": _s(totals["wheat"]),
               "total": _s(totals["maize"] + totals["wheat"]),
               "unit": unit,
               "pending": _s(pending["maize"] + pending["wheat"]),
               "available": _s(totals["maize"] + totals["wheat"]
                               - pending["maize"] - pending["wheat"]),
               "by_material": {}}
        out["value"] = out["total"]
        out["pending_maize"] = _s(pending["maize"])
        out["pending_wheat"] = _s(pending["wheat"])
        out["available_maize"] = _s(totals["maize"] - pending["maize"])
        out["available_wheat"] = _s(totals["wheat"] - pending["wheat"])
        for mat in ("maize", "wheat"):
            out["by_material"][mat] = {
                "key": name, "label": label, "material": mat,
                "unit": unit, "total": _s(totals[mat]),
                "pending": _s(pending[mat]),
                "available": _s(totals[mat] - pending[mat])}
        return out

    def from_loc(key):
        rows = loc.get(key, {})
        totals = {m: _dec(rows.get(m, {}).get("total"))
                  for m in ("maize", "wheat")}
        pending = {m: _dec(rows.get(m, {}).get("pending"))
                   for m in ("maize", "wheat")}
        return totals, pending

    def clean_totals():
        # Clean custody = with cleaner + clean store + transit legacy.
        totals = {"maize": Decimal("0"), "wheat": Decimal("0")}
        pending = {"maize": Decimal("0"), "wheat": Decimal("0")}
        for key in ("cleaning_bags", "clean_store_bags"):
            tt, pp = from_loc(key)
            totals = _add_mat(totals, tt); pending = _add_mat(pending, pp)
        if BagPos is not None and not _month_loc:
            totals = _add_mat(totals, _mat_totals(
                BagPos, "bags", location="transit"))
        return totals, pending

    builders = {
        "raw": lambda: stage("raw", "Raw store", "bags",
                             *from_loc("raw_store_bags")),
        "clean": lambda: stage("clean", "Clean", "bags", *clean_totals()),
        "production": lambda: stage(
            "production", "Production", "bags",
            *from_loc("production_bags")),
        "mill": lambda: stage("mill", "Mill", "kg",
                              *from_loc("milled_flour")),
        "pack": lambda: stage("pack", "Pack", "packs",
                              *from_loc("production_packs")),
        "finished": lambda: stage(
            "finished", "Finished store", "packs",
            *from_loc("finished_store_packs")),
        "sales": lambda: _sales_stage(stage, from_loc, role, user,
                                      _month_loc),
        "with_cleaners": lambda: stage(
            "with_cleaners", "With cleaners", "bags",
            *from_loc("cleaning_bags")),
        "warehouse": lambda: stage(
            "warehouse", "Warehouse", "packs",
            *from_loc("warehouse_packs")),
        "bran": lambda: stage("bran", "Bran", "bags",
                              *from_loc("bran_bags")),
    }
    allowed = {
        "raw_store": ("raw", "clean", "bran"),
        "production": ("production", "mill", "pack"),
        "finished_store": ("finished", "warehouse"),
        "sales_manager": ("sales",),
        "gm": ("raw", "clean", "production", "mill", "pack",
               "finished", "sales", "warehouse", "bran"),
        "md": ("raw", "clean", "production", "mill", "pack",
               "finished", "sales", "warehouse", "bran"),
    }.get(role, ())  # fail closed: unknown role sees no stages
    if include_with_cleaners and "with_cleaners" not in allowed:
        allowed = tuple(allowed) + ("with_cleaners",)
    return [builders[name]() for name in allowed]


def _md_pack_price(channel, material, size_kg=Decimal("10")):
    """MD-set PriceConfig price for channel/material/size, or None."""
    PriceConfig = _m("pricing.PriceConfig")
    if PriceConfig is None:
        return None
    size = _dec(size_kg) or Decimal("10")
    label = f"{int(size)}kg" if size == size.to_integral_value() else None
    if label is None:
        return None
    try:
        price = PriceConfig.get_active_price(
            channel, material, label, timezone.localdate())
    except Exception:
        return None
    return _dec(price) if price else None


def _sm_liability(user):
    """Packs in the SM's own hands x MD sales-manager price.

    Team packs are excluded (they are in team members' hands; the
    sales hero stage includes them). Amount is summed per
    material/size row; `price` is the single MD price when every
    held row shares it, else null. Any held row without an MD
    price makes amount/price null -- never estimated."""
    SalesStock = _m("bag_stock.SalesManagerStock")
    packs = Decimal("0"); amount = Decimal("0"); prices = set()
    priced = True
    if SalesStock is not None and user is not None:
        for row in SalesStock.objects.filter(officer_id=user.pk):
            held = _dec(row.packs)
            if held <= 0:
                continue
            packs += held
            price = _md_pack_price("sales_manager", row.material,
                                   row.pack_size_kg)
            if price is None:
                priced = False
            else:
                prices.add(price)
                amount += held * price
    if not priced:
        return {"packs": _s(packs), "amount": None, "price": None}
    price = prices.pop() if len(prices) == 1 else None
    if packs == 0:
        price = _md_pack_price("sales_manager", "maize")
    return {"packs": _s(packs), "amount": _s(amount),
            "price": _s(price) if price is not None else None}


def _company_packs():
    """Unsold packs in company custody: finished production +
    finished store + sales (SM/GM + team). Warehouse packs have
    left the factory and are not counted here."""
    totals = {"maize": Decimal("0"), "wheat": Decimal("0")}
    for label in ("bag_stock.FinishedProductionStock",
                  "bag_stock.FinishedStoreStock",
                  "bag_stock.SalesManagerStock"):
        model = _m(label)
        if model is not None:
            totals = _add_mat(totals, _mat_totals(model, "packs"))
    return _add_mat(totals, _team_goods())


def _sales_totals(start, end, user=None, scope_own=False):
    """(packs, amount) on the one sales basis: reported + direct
    completed/confirmed + team not corrected + warehouse results;
    amount also + bran money received (bags not packs). Own-scope
    excludes warehouse/bran (not that person's sales)."""
    packs = Decimal("0"); amount = Decimal("0")
    specs = (("commerce.ReportedSale", "packs", "total", {}),
             ("sales.DirectSalePayment", "qty_sold",
              "total_sale_value",
              {"status__in": DIRECT_SALE_STATUSES}),
             ("sales.SalesResult", "qty_sold", "gross_value",
              {"is_corrected": False}))
    for label, pack_field, amount_field, extra in specs:
        model = _m(label)
        if model is None:
            continue
        flt = dict(extra)
        if start:
            flt["date__gte"] = start
        if end:
            flt["date__lte"] = end
        if scope_own and user is not None:
            flt["recorded_by_id"] = user.pk
        packs += _sum(model, pack_field, **flt)
        amount += _sum(model, amount_field, **flt)
    if not scope_own:
        wh_packs, wh_amount = _warehouse_period(start, end)
        _bran_bags, bran_received = _bran_period(start, end)
        packs += wh_packs
        amount += wh_amount + bran_received
    return packs, amount


def sales_channel_totals(start=None, end=None):
    return _memo(("agg", "sales_channel_totals", (start, end)),
                 lambda: _sales_channel_totals_impl(start, end))


def _sales_channel_totals_impl(start=None, end=None):
    """Channels on the one sales basis: SM (reported + team not
    corrected) + direct completed/confirmed + warehouse results
    = total packs; total amount also + bran money received."""
    def _spec(label, packs_f, amount_f, extra=None):
        model = _m(label)
        flt = dict(extra or {})
        if start:
            flt["date__gte"] = start
        if end:
            flt["date__lte"] = end
        return (_sum(model, packs_f, **flt),
                _sum(model, amount_f, **flt))
    rep_p, rep_a = _spec("commerce.ReportedSale", "packs", "total")
    team_p, team_a = _spec("sales.SalesResult", "qty_sold",
                           "gross_value", {"is_corrected": False})
    dir_p, dir_a = _spec("sales.DirectSalePayment", "qty_sold",
                         "total_sale_value",
                         {"status__in": DIRECT_SALE_STATUSES})
    wh_p, wh_a = _warehouse_period(start, end)
    bran_bags, bran_a = _bran_period(start, end)
    sm_p, sm_a = rep_p + team_p, rep_a + team_a
    total_p = sm_p + dir_p + wh_p
    total_a = sm_a + dir_a + wh_a + bran_a
    return {
        "sales_managers": {"packs": _s(sm_p), "amount": _s(sm_a),
                           "reported_packs": _s(rep_p),
                           "reported_amount": _s(rep_a),
                           "team_packs": _s(team_p),
                           "team_amount": _s(team_a)},
        "direct": {"packs": _s(dir_p), "amount": _s(dir_a)},
        "warehouse": {"packs": _s(wh_p), "amount": _s(wh_a)},
        "bran": {"bags": _s(bran_bags), "packs": "0.00",
                 "amount": _s(bran_a), "received": _s(bran_a),
                 "unit": "bags"},
        "total": {"packs": _s(total_p), "amount": _s(total_a)},
        "sm_packs": _s(sm_p), "sm_amount": _s(sm_a),
        "direct_packs": _s(dir_p), "direct_amount": _s(dir_a),
        "warehouse_packs": _s(wh_p), "warehouse_amount": _s(wh_a),
        "bran_bags": _s(bran_bags), "bran_amount": _s(bran_a),
        "total_packs": _s(total_p),
        "total_amount": _s(total_a),
        "basis": SALES_BASIS,
    }


def _sm_unsold(as_of=None):
    """Unsold Sales Manager + team packs and their expected company
    value (SM price net of retained commission -- the same money
    basis as sold expected company money, so a pack moving from
    unsold to sold does not change the SM debt by the commission).

    Live: the custody stock rows for Sales Manager officers plus
    packs still with team members. GM officer packs are never
    included. At ``as_of``: packs received by Sales Managers up to
    that date, less packs sold (own reported + team) up to that
    date, per material, never below zero.
    Returns (value, {material: packs})."""
    from .custody import _expected_pack_value
    D0 = Decimal("0")
    packs = {"maize": D0, "wheat": D0}
    value = D0
    if as_of is None:
        from .balances import officer_ids_for_role
        Stock = _m("bag_stock.SalesManagerStock")
        if Stock is not None:
            for row in Stock.objects.filter(
                    officer_id__in=officer_ids_for_role(
                        "sales_manager")):
                if row.material not in packs:
                    continue
                held = _dec(row.packs)
                packs[row.material] += held
                value += held * _expected_pack_value(
                    "sales_manager", row.material, row.pack_size_kg)
        try:
            from .team_sales import all_team_goods
            team = all_team_goods()
        except Exception:
            team = {}
        for mat in packs:
            held = _dec(team.get(mat))
            packs[mat] += held
            value += held * _expected_pack_value(
                "sales_manager", mat, Decimal("10"))
        return value, packs
    from .balances import officer_ids_for_role
    Goods = _m("bag_stock.SalesGoodsHandover")
    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    sm_ids = officer_ids_for_role("sales_manager")
    for mat in packs:
        received = _sum(Goods, "received_packs", material=mat,
                        recipient_id__in=sm_ids, date__lte=as_of)
        sold = _sum(Reported, "packs", material=mat,
                    date__lte=as_of)
        team_sold = _sum(Team, "qty_sold", material_type=mat,
                         is_corrected=False, date__lte=as_of) \
            + _sum(Team, "qty_pieces_sold", material_type=mat,
                   is_corrected=False, date__lte=as_of) / Decimal("10")
        packs[mat] = max(D0, received - sold - team_sold)
        value += packs[mat] * _expected_pack_value(
            "sales_manager", mat, Decimal("10"))
    return value, packs


def owed_to_company(month=None, as_of=None):
    """Single source for OWED TO COMPANY (Sarah 2026-12-31).

    Three disjoint components sum to the total:
    * sales_managers -- sold money not yet sent to the GM
      (expected company money from own + team sales, customer
      unpaid inside it, less SM money the GM has CONFIRMED
      receiving; a pending SM->GM send still sits here until the
      GM confirms) PLUS the expected company value of unsold
      packs with the Sales Manager and his team.
    * warehouses -- unpaid packs still with warehouses at the MD
      warehouse price (snapshot value received, less result
      payments and accepted returns).
    * general_manager -- direct-sale money balance not sent to
      the MD plus Sales Manager money with the GM not sent to
      the MD plus bran money in the GM's hand not sent to the MD
      (Sarah 2027-01-01: GM confirms the bran record, holds the
      customer-paid money). Each part is exactly that Send-to-MD source's
      Available figure. Unsold GM packs are NEVER GM debt, and
      direct customer unpaid is not GM debt either (the GM cannot
      send money he has not received). A GM->MD send is Pending
      the moment it is sent: separate, not GM debt, never MD
      owing; MD confirmation deducts it for good and only clears
      the Pending (it never moves the GM figure a second time).
    ``month`` (past month) / ``as_of``
    give the outstanding position at that month/period end; no
    month is the live position.
    """
    # A period ending today (report summary opens on today) is
    # the live position, not a historical as-of reconstruction:
    # the historical sums are unscoped and would resurrect the
    # huge legacy figure on that one surface (2027-01-01).
    if as_of is not None and as_of >= timezone.localdate():
        as_of = None
    return _memo(("agg", "owed_to_company",
                  (month, as_of.isoformat() if as_of else None)),
                 lambda: _owed_to_company_impl(month, as_of))


def _owed_to_company_impl(month=None, as_of=None):
    from .month_scope import is_past_month, parse as _parse_month
    if as_of is None and is_past_month(month):
        as_of = _parse_month(month)[1]
    D0 = Decimal("0")

    def dflt(field="date"):
        return {f"{field}__lte": as_of} if as_of else {}

    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    Direct = _m("sales.DirectSalePayment")
    CustPay = _m("commerce.ReportedCustomerPayment")
    Follow = _m("sales.DirectSaleFollowUpPayment")
    Handover = _m("commerce.MoneyHandover")
    Receipt = _m("commerce.MoneyHandoverReceipt")

    # --- Sales Manager component (own + team; customers inside) ---
    sm_expected = _sum(Reported, "expected_company_amount", **dflt()) \
        + _sum(Team, "net_due_to_company", is_corrected=False, **dflt())
    sm_customer_owed = D0
    if Reported is not None:
        follow_by_sale = {}
        if CustPay is not None:
            for row in CustPay.objects.filter(**dflt()).values(
                    "sale_id").annotate(t=Sum("amount")):
                follow_by_sale[row["sale_id"]] = _dec(row["t"])
        for pk, expected, paid in Reported.objects.filter(
                **dflt()).values_list(
                    "pk", "expected_company_amount", "amount_paid"):
            unpaid = _dec(expected) - _dec(paid) \
                - follow_by_sale.get(pk, D0)
            if unpaid > 0:
                sm_customer_owed += unpaid
    team_customer_owed = D0
    if Team is not None:
        for net_due, returned in Team.objects.filter(
                is_corrected=False, **dflt()).values_list(
                    "net_due_to_company", "amount_returned"):
            unpaid = _dec(net_due) - _dec(returned)
            if unpaid > 0:
                team_customer_owed += unpaid
    sm_customer_owed += team_customer_owed

    def receipts(route=None, sources=None):
        if Receipt is None:
            return D0
        flt = {}
        if route:
            flt["handover__route"] = route
        if sources is not None:
            flt["handover__source__in"] = sources
        return _dec(Receipt.objects.filter(
            **flt, **dflt("created_at__date")).exclude(
                corrections__status="approved").aggregate(
                    t=Sum("amount"))["t"])

    # SM money moves to the GM component only on GM confirmation
    # (MoneyHandover receipts plus website SM payments confirmed
    # by the GM -- the same movement recorded on the website).
    from .balances import legacy_gm_confirmed, legacy_gm_pending, \
        legacy_sm_confirmed
    sm_confirmed_to_gm = receipts(route="sales_to_gm") \
        + legacy_sm_confirmed(as_of=as_of)

    # --- Direct sales (GM): money actually received and held.
    # Customer unpaid is tracked separately below; it is never GM
    # debt and never part of the GM component. ---
    direct_held = D0
    direct_unpaid = D0
    direct_total = D0
    if Direct is not None:
        follow_by_sale = {}
        if Follow is not None:
            for row in Follow.objects.filter(
                    sale__status__in=DIRECT_SALE_STATUSES,
                    **dflt()).values("sale_id").annotate(
                        t=Sum("amount")):
                follow_by_sale[row["sale_id"]] = _dec(row["t"])
        for pk, total, cash, transfer in Direct.objects.filter(
                status__in=DIRECT_SALE_STATUSES, **dflt()).values_list(
                    "pk", "total_sale_value", "amount_received_cash",
                    "amount_received_transfer"):
            held = _dec(cash) + _dec(transfer) \
                + follow_by_sale.get(pk, D0)
            direct_held += held
            direct_total += _dec(total)
            if _dec(total) > held:
                direct_unpaid += _dec(total) - held
    # --- GM -> MD: sent = Pending + MD-confirmed; both leave GM.
    # Pending is a send still waiting for the MD (pending/review).
    # A part-confirmed send's shortfall stays owing on the GM, so
    # it is back in his not-yet-sent balance, not Pending. ---
    # Bran-source sends deduct from the bran part of the GM
    # component, exactly like the other sources.
    sent_sources = ("direct_sales", "sales_manager_money",
                    "bran_money", "")
    gm_confirmed_by_md = receipts(route="gm_to_md",
                                  sources=sent_sources)
    confirmed_by_source = {
        src: receipts(route="gm_to_md", sources=(src,))
        for src in sent_sources}
    pending_by_source = {src: D0 for src in sent_sources}
    if Handover is not None:
        receipt_by_handover = {}
        if Receipt is not None:
            for row in Receipt.objects.filter(
                    handover__route="gm_to_md",
                    **dflt("created_at__date")).exclude(
                        corrections__status="approved").values(
                            "handover_id").annotate(t=Sum("amount")):
                receipt_by_handover[row["handover_id"]] = _dec(row["t"])
        for h in Handover.objects.filter(
                route="gm_to_md", source__in=sent_sources, **dflt()):
            remainder = _dec(h.amount) \
                - receipt_by_handover.get(h.pk, D0)
            if remainder <= 0:
                continue
            decided_after = bool(
                as_of and h.decided_at
                and h.decided_at.date() > as_of)
            if h.status in ("pending", "review") \
                    or decided_after:
                pending_by_source[h.source or ""] += remainder
    # Website GM remittances are direct-source sends: pending_md
    # is Pending separate, confirmed deducts for good.
    pending_by_source["direct_sales"] += legacy_gm_pending(as_of=as_of)
    confirmed_by_source["direct_sales"] += legacy_gm_confirmed(
        as_of=as_of)
    gm_confirmed_by_md += legacy_gm_confirmed(as_of=as_of)
    gm_pending_to_md = sum(pending_by_source.values(), D0)
    gm_sent_to_md = gm_pending_to_md + gm_confirmed_by_md
    sent_by_source = {src: pending_by_source[src]
                      + confirmed_by_source[src]
                      for src in sent_sources}

    # --- Opening money baselines, by the holder's role ---
    opening = {"sales_manager": D0, "gm": D0}
    Opening = _m("api_v1.OpeningBalance")
    User = _m("accounts.User")
    if Opening is not None and User is not None:
        from . import auth as _A
        roles = {u.pk: _A.role_of(u) for u in User.objects.all()}
        for staff_id, delta in Opening.objects.filter(
                balance_type="money",
                **dflt("created_at__date")).values_list(
                    "staff_id", "delta"):
            role = roles.get(staff_id)
            if role in opening:
                opening[role] += _dec(delta)

    # --- Warehouses outstanding (same rows as Warehouse accounts) ---
    warehouse_owing = D0
    warehouse_unpriced_packs = 0
    try:
        from .contract_b import warehouse_account_rows
        wh_rows = warehouse_account_rows(as_of=as_of) if as_of \
            else warehouse_account_rows()
        warehouse_owing = sum(
            (_dec(r["owe"]) for r in wh_rows), D0)
        warehouse_unpriced_packs = sum(
            int(r.get("unpriced_packs") or 0) for r in wh_rows)
    except Exception:
        wh_rows = []

    # --- Sales Manager debt: sold money not sent to the GM plus
    # the expected company value of unsold SM/team packs. ---
    sm_sold_not_sent = sm_expected + opening["sales_manager"] \
        - sm_confirmed_to_gm
    sm_unsold_value, sm_unsold_packs = _sm_unsold(as_of)
    sm_owing = sm_sold_not_sent + sm_unsold_value

    # --- GM debt: each Send-to-MD source's Available figure.
    # Direct = direct-sale money received, less direct-source
    # sends (Pending and MD-confirmed alike). Manager = SM money
    # the GM confirmed receiving, less manager-source sends.
    # Legacy sends with no source are attributed across the GM's
    # direct / manager / bran pools in proportion, exactly as
    # balances.gm_money_pools does, so each not-yet-sent figure
    # here equals that source's Available on Send to MD. Unsold
    # GM packs and direct customer unpaid never enter this. ---
    BranSale = _m("production.BrandSale")
    bran_gross = _sum(BranSale, "amount_cash", **dflt()) \
        + _sum(BranSale, "amount_transfer", **dflt())
    legacy_sent = sent_by_source[""]
    pool_gross = direct_held + sm_confirmed_to_gm + bran_gross
    legacy_direct = (legacy_sent * direct_held / pool_gross
                     if pool_gross > 0 else D0)
    legacy_manager = (legacy_sent * sm_confirmed_to_gm / pool_gross
                      if pool_gross > 0 else D0)
    legacy_bran = (legacy_sent * bran_gross / pool_gross
                   if pool_gross > 0 else D0)
    direct_not_yet_sent = direct_held \
        - sent_by_source["direct_sales"] - legacy_direct
    manager_not_yet_sent = sm_confirmed_to_gm \
        - sent_by_source["sales_manager_money"] - legacy_manager
    bran_not_yet_sent = bran_gross \
        - sent_by_source["bran_money"] - legacy_bran
    gm_owing = direct_not_yet_sent + manager_not_yet_sent \
        + bran_not_yet_sent + opening["gm"]
    if not as_of:
        # Live GM component = the current GM holder's own money
        # pools, exactly the custody cards / Send-to-MD Available
        # (Sarah 2027-01-01). The all-history sums above are
        # unscoped (every recorder/actor/sender ever), so huge
        # legacy records not in this GM's hands inflated owed to
        # hundreds of millions while his cards showed 54,011.
        # Gross sales and customer unpaid never enter the pools.
        # With no GM holder the all-history position stands (the
        # money is still the company's, held by nobody named).
        try:
            # Vacant GM covered by another staff member: that
            # cover holds the GM money (incl. bran) and owes it.
            from .role_management import effective_holder as _holder
            _gm_holder, _gm_is_cover, _gm_conflicts = _holder("gm")
        except Exception:
            _gm_holder = None
        if _gm_holder is not None:
            from .balances import gm_money_pools as _pools_fn
            _pools = _pools_fn(_gm_holder)
            direct_not_yet_sent = _dec(
                _pools["direct_sales"]["available"])
            manager_not_yet_sent = _dec(
                _pools["sales_manager_money"]["available"])
            bran_not_yet_sent = _dec(
                _pools["bran_money"]["available"])
            # Opening money already sits in the direct pool.
            gm_owing = direct_not_yet_sent + manager_not_yet_sent \
                + bran_not_yet_sent
            pending_by_source = {
                "direct_sales": _dec(
                    _pools["direct_sales"]["pending"]),
                "sales_manager_money": _dec(
                    _pools["sales_manager_money"]["pending"]),
                "bran_money": _dec(_pools["bran_money"]["pending"]),
                "": D0}
            confirmed_by_source = {
                "direct_sales": _dec(
                    _pools["direct_sales"]["sent_to_md"]),
                "sales_manager_money": _dec(
                    _pools["sales_manager_money"]["sent_to_md"]),
                "bran_money": _dec(
                    _pools["bran_money"]["sent_to_md"]),
                "": D0}
            gm_pending_to_md = sum(pending_by_source.values(), D0)
            gm_confirmed_by_md = sum(
                confirmed_by_source.values(), D0)
            gm_sent_to_md = gm_pending_to_md + gm_confirmed_by_md
    total = sm_owing + warehouse_owing + gm_owing
    with_customers = sm_customer_owed + direct_unpaid
    basis_label = ("outstanding_at_month_end" if as_of and month
                   else "outstanding_at_period_end" if as_of
                   else "current_outstanding")
    return {
        "month": month,
        "as_of": as_of.isoformat() if as_of else None,
        "month_basis": basis_label,
        "owed_basis": basis_label,
        # The three disjoint components; they sum to the total.
        "components": {
            "sales_managers": _s(sm_owing),
            "warehouses": _s(warehouse_owing),
            "general_manager": _s(gm_owing),
        },
        "component_rows": [
            {"key": "sales_managers",
             "label": "Sales Managers (sold money not sent to GM "
                      "+ unsold packs)",
             "amount": _s(sm_owing)},
            {"key": "warehouses",
             "label": "Warehouses (unpaid packs at MD price)",
             "amount": _s(warehouse_owing)},
            {"key": "general_manager",
             "label": "General Manager (not yet sent to MD)",
             "amount": _s(gm_owing)},
        ],
        "owed_to_company_total": _s(total),
        "owed_total": _s(total),
        "total_owed": _s(total),
        # Sales Manager component and its detail.
        "with_sales_managers": _s(sm_owing),
        "sales_managers_owing": _s(sm_owing),
        "sm_owing": _s(sm_owing),
        "sales_manager_owing": _s(sm_owing),
        "sm_expected_company_money": _s(sm_expected),
        "sm_sold_money_not_sent_to_gm": _s(sm_sold_not_sent),
        "sm_sold_not_sent": _s(sm_sold_not_sent),
        "sm_unsold_packs_value": _s(sm_unsold_value),
        "sm_unsold_value": _s(sm_unsold_value),
        "sm_unsold_packs": _s(sum(sm_unsold_packs.values(), D0)),
        "sm_unsold_packs_by_material": {
            m: _s(v) for m, v in sm_unsold_packs.items()},
        "sm_customer_owed": _s(sm_customer_owed),
        "team_customer_owed": _s(team_customer_owed),
        "sm_confirmed_to_gm": _s(sm_confirmed_to_gm),
        # Warehouse component and its detail.
        "with_warehouses": _s(warehouse_owing),
        "warehouses_owing": _s(warehouse_owing),
        "warehouse_outstanding": _s(warehouse_owing),
        "warehouse_owing": _s(warehouse_owing),
        "warehouse_unpriced_packs": warehouse_unpriced_packs,
        "warehouse_price_unknown": warehouse_unpriced_packs > 0,
        # GM component and its detail.
        "with_general_manager": _s(gm_owing),
        "general_manager_owing": _s(gm_owing),
        "gm_owing": _s(gm_owing),
        "gm_not_yet_sent_to_md": _s(gm_owing),
        "not_yet_sent_to_md": _s(gm_owing),
        "direct_sales_held": _s(direct_held),
        "direct_customer_unpaid": _s(direct_unpaid),
        "direct_customer_owed": _s(direct_unpaid),
        "direct_sales_total": _s(direct_total),
        # The three GM sub-parts. Each equals that Send-to-MD
        # source's Available figure; together (plus any opening
        # money baseline) they are the GM component. Unsold GM
        # packs are never in either part.
        "direct_owing": _s(direct_not_yet_sent),
        "direct_not_yet_sent_to_md": _s(direct_not_yet_sent),
        "direct_sales_not_yet_sent": _s(direct_not_yet_sent),
        "manager_not_yet_sent_to_md": _s(manager_not_yet_sent),
        "sales_manager_money_not_yet_sent": _s(manager_not_yet_sent),
        "bran_not_yet_sent_to_md": _s(bran_not_yet_sent),
        "bran_money_not_yet_sent": _s(bran_not_yet_sent),
        "bran_owing": _s(bran_not_yet_sent),
        "gm_bran_money": _s(bran_not_yet_sent),
        "gm_held_confirmed_sm_money": _s(manager_not_yet_sent),
        "gm_confirmed_sm_money": _s(sm_confirmed_to_gm),
        "gm_opening_money": _s(opening["gm"]),
        "sm_opening_money": _s(opening["sales_manager"]),
        # GM -> MD Pending: sent, not GM debt, never MD owing.
        "gm_to_md_pending": _s(gm_pending_to_md),
        "pending_to_md": _s(gm_pending_to_md),
        "md_pending_receipt": _s(gm_pending_to_md),
        "gm_to_md_confirmed": _s(gm_confirmed_by_md),
        "gm_to_md_sent_total": _s(gm_sent_to_md),
        "gm_to_md_pending_by_source": {
            k or "unsourced": _s(v)
            for k, v in pending_by_source.items()},
        "gm_to_md_confirmed_by_source": {
            k or "unsourced": _s(v)
            for k, v in confirmed_by_source.items()},
        "md_owing": "0.00",
        # Customer unpaid shown separately, never added again:
        # SM customer unpaid sits inside the SM sold-money part;
        # direct customer unpaid is owed by customers, not by
        # the GM, and is outside the GM component.
        "with_customers": _s(with_customers),
        "customer_owed_total": _s(with_customers),
        "basis": (
            "Owed to company = Sales Managers + Warehouses + "
            "General Manager. Sales Managers = sold money not "
            "sent to the GM (expected company money from own and "
            "team sales, customer unpaid inside it, less SM money "
            "the GM confirmed receiving; a pending SM to GM send "
            "stays with Sales Managers until the GM confirms) "
            "plus the expected company value of unsold packs "
            "with the Sales Manager and his team. Warehouses = "
            "unpaid packs still with warehouses at the MD "
            "warehouse price. General Manager = direct-sale "
            "money balance not sent to the MD plus Sales Manager "
            "money and bran money with the GM not sent to the MD, "
            "each equal to "
            "that Send-to-MD source's Available figure; unsold "
            "GM packs are never GM debt. A GM to MD send is "
            "Pending from when it is sent (separate, not GM "
            "debt, never MD owing); MD confirmation deducts it "
            "for good and only clears that Pending."
            + (" Position at the end of the selected month/period."
               if as_of else " Live position.")),
    }


def _loc_card_fields(loc):
    """Card fields from location rows, one basis everywhere.

    Raw & clean = raw store + clean store ONLY (bags with cleaners
    are their own card/stage); its maize/wheat/available/pending
    come from those same two rows, so value = maize + wheat =
    available + pending (2026-12-30f: was 211 vs 205 + 120)."""
    def row(key, mat):
        return (loc.get(key) or {}).get(mat) or {}
    def total(key):
        return sum((_dec(row(key, m).get("total"))
                    for m in ("maize", "wheat")), Decimal("0"))
    def by_mat(keys, field):
        return {m: _s(sum((_dec(row(k, m).get(field)) for k in keys),
                          Decimal("0")))
                for m in ("maize", "wheat")}
    def field_total(keys, field):
        return _s(sum((_dec(row(k, m).get(field))
                       for k in keys for m in ("maize", "wheat")),
                      Decimal("0")))
    raw_clean_keys = ("raw_store_bags", "clean_store_bags")
    sales_keys = ("sales_packs", "team_packs")
    company_keys = ("production_packs", "finished_store_packs",
                    "sales_packs", "gm_packs", "team_packs")
    return {
        "raw_bags": _s(total("raw_store_bags")),
        "clean_bags": _s(total("clean_store_bags")),
        "cleaning_bags": _s(total("cleaning_bags")),
        "raw_clean_bags": field_total(raw_clean_keys, "total"),
        "raw_clean_maize": by_mat(raw_clean_keys, "total")["maize"],
        "raw_clean_wheat": by_mat(raw_clean_keys, "total")["wheat"],
        "raw_clean_available": field_total(raw_clean_keys,
                                           "available"),
        "raw_clean_pending": field_total(raw_clean_keys, "pending"),
        "raw_clean_available_maize":
            by_mat(raw_clean_keys, "available")["maize"],
        "raw_clean_available_wheat":
            by_mat(raw_clean_keys, "available")["wheat"],
        "raw_clean_pending_maize":
            by_mat(raw_clean_keys, "pending")["maize"],
        "raw_clean_pending_wheat":
            by_mat(raw_clean_keys, "pending")["wheat"],
        "production_bags": _s(total("production_bags")),
        "finished_packs": _s(total("finished_store_packs")),
        "finished_maize": by_mat(("finished_store_packs",),
                                 "total")["maize"],
        "finished_wheat": by_mat(("finished_store_packs",),
                                 "total")["wheat"],
        "finished_available": field_total(
            ("finished_store_packs",), "available"),
        "finished_pending": field_total(
            ("finished_store_packs",), "pending"),
        "sales_manager_packs": field_total(sales_keys, "total"),
        "sales_manager_maize": by_mat(sales_keys, "total")["maize"],
        "sales_manager_wheat": by_mat(sales_keys, "total")["wheat"],
        "sales_manager_available": field_total(sales_keys,
                                               "available"),
        "sales_manager_pending": field_total(sales_keys, "pending"),
        "gm_packs": field_total(("gm_packs",), "total"),
        "gm_maize": by_mat(("gm_packs",), "total")["maize"],
        "gm_wheat": by_mat(("gm_packs",), "total")["wheat"],
        "warehouse_packs": field_total(("warehouse_packs",), "total"),
        "warehouse_maize": by_mat(("warehouse_packs",), "total")["maize"],
        "warehouse_wheat": by_mat(("warehouse_packs",), "total")["wheat"],
        "warehouse_available": field_total(
            ("warehouse_packs",), "available"),
        "warehouse_pending": field_total(
            ("warehouse_packs",), "pending"),
        "company_packs": field_total(company_keys, "total"),
        "company_maize": by_mat(company_keys, "total")["maize"],
        "company_wheat": by_mat(company_keys, "total")["wheat"],
        "company_available": field_total(company_keys, "available"),
        "company_pending": field_total(company_keys, "pending"),
    }


def _month_md_totals(role, user, month):
    """MD/GM card figures for a past month: that month's recorded
    activity (zero when none), same keys as the current cards."""
    from .month_scope import month_location_totals, month_money, \
        parse as _pm
    start, end, _key = _pm(month)
    loc = month_location_totals(month)
    money = month_money(month, role, user)
    owed = owed_to_company(month=month)
    return {
        **_loc_card_fields(loc),
        "month": _key, "month_basis": "month_activity",
        "owed_oldest_days": None,
        "owed_today": "0.00",
        "sales_today_packs": _s(money["sales_packs"]),
        "sales_today_amount": _s(money["sales_amount"]),
        "customer_owed_total": owed["customer_owed_total"],
        "owed_customers": 0,
        **owed,
        # Dashboard cards are month activity; the owed object keeps
        # its own outstanding-at-month-end basis inside itself.
        "month": _key, "month_basis": "month_activity",
        "sales_by_channel": sales_channel_totals(start, end),
        "sales_week_packs": _s(money["sales_packs"]),
        "sales_week_amount": _s(money["sales_amount"]),
        "sales_month_packs": _s(money["sales_packs"]),
        "sales_month_amount": _s(money["sales_amount"]),
        "sales_basis": SALES_BASIS,
        "sales_period_basis": "selected_month",
    }


def _md_totals(role, user, month=None):
    return _memo(("agg", "_md_totals",
                  (role, getattr(user, "pk", None), month)),
                 lambda: __md_totals_impl(role, user, month))


def __md_totals_impl(role, user, month=None):
    from .month_scope import is_past_month
    if is_past_month(month):
        return _month_md_totals(role, user, month)
    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    balances = customer_balances(role, user)
    owed_customers = sum(
        1 for c in balances.get("customers", [])
        if _dec(c.get("outstanding_balance")) > 0)
    week_packs, week_amount = _sales_totals(week_start, today)
    _oldest = [c.get("oldest_days") for c in balances.get("customers", [])
               if c.get("oldest_days") is not None
               and _dec(c.get("outstanding_balance")) > 0]
    _today_packs, _today_amount = _sales_totals(today, today)
    _loc = {}
    try:
        from .balances import location_totals
        _loc = location_totals()
    except Exception:
        _loc = {}
    return {
        **_loc_card_fields(_loc),
        "owed_oldest_days": max(_oldest) if _oldest else None,
        "owed_today": _s(sum((_dec(c.get("outstanding_balance"))
                               for c in balances.get("customers", [])
                               if c.get("since") == today.isoformat()),
                              Decimal("0"))),
        "sales_today_packs": _s(_today_packs),
        "sales_today_amount": _s(_today_amount),
        "customer_owed_total": balances.get("total_outstanding",
                                            "0.00"),
        "owed_customers": owed_customers,
        **owed_to_company(),
        "sales_by_channel": sales_channel_totals(),
        "sales_week_packs": _s(week_packs),
        "sales_week_amount": _s(week_amount),
        "sales_basis": SALES_BASIS,
    }


def _balance_captions(role, user, month=None):
    """MD price (10kg, per material) + cash/transfer tender split
    of recorded receipts in scope. Money roles only; other roles
    get nulls (fail closed)."""
    if role not in ("sales_manager", "gm", "md") or user is None:
        return {"md_price": None, "cash": None, "transfer": None}
    channel = "sales_manager" if role == "sales_manager" else "company"
    prices = {m: _md_pack_price(channel, m) for m in ("maize", "wheat")}
    md_price = {m: (_s(p) if p is not None else None)
                for m, p in prices.items()}
    CustPay = _m("commerce.ReportedCustomerPayment")
    Direct = _m("sales.DirectSalePayment")
    from .month_scope import is_past_month, parse as _pm
    _dflt = {}
    if is_past_month(month):
        _b = _pm(month)
        _dflt = {"date__gte": _b[0], "date__lte": _b[1]}
    cash = Decimal("0"); transfer = Decimal("0")
    if role in ("sales_manager", "md"):
        flt = ({"recorded_by_id": user.pk}
               if role == "sales_manager" else {})
        cash += _sum(CustPay, "amount", method="cash", **flt, **_dflt)
        transfer += _sum(CustPay, "amount", method="transfer",
                         **flt, **_dflt)
    if role in ("gm", "md"):
        flt = {"recorded_by_id": user.pk} if role == "gm" else {}
        _dok = {"status__in": DIRECT_SALE_STATUSES}
        cash += _sum(Direct, "amount_received_cash",
                     **flt, **_dflt, **_dok)
        transfer += _sum(Direct, "amount_received_transfer",
                         **flt, **_dflt, **_dok)
        Follow = _m("sales.DirectSaleFollowUpPayment")
        if Follow is not None:
            _fflt = ({"recorded_by_id": user.pk}
                     if role == "gm" else {})
            cash += _sum(Follow, "amount", method="cash",
                         sale__status__in=DIRECT_SALE_STATUSES,
                         **_fflt, **_dflt)
            transfer += _sum(Follow, "amount", method="transfer",
                             sale__status__in=DIRECT_SALE_STATUSES,
                             **_fflt, **_dflt)
    prices_1kg = {m: _md_pack_price(channel, m, Decimal("1"))
                  for m in ("maize", "wheat")}
    return {"md_price": md_price,
            "md_price_1kg": {m: (_s(p) if p is not None else None)
                             for m, p in prices_1kg.items()},
            "cash": _s(cash), "transfer": _s(transfer),
            "basis": "Cash/transfer split of recorded customer and "
                     "direct-sale receipts in scope (recorded "
                     "receipts, not a separate cash-in-hand count)."}


def dashboard_figures(role, user, month=None):
    return _memo(("agg", "dashboard_figures",
                  (role, getattr(user,'pk',None), month)),
                 lambda: _dashboard_figures_impl(role, user, month))


def _dashboard_figures_impl(role, user, month=None):
    today = timezone.localdate()
    from .month_scope import is_past_month, month_location_totals, \
        parse as _pm, snapshot_balances
    _month = month if is_past_month(month) else None
    _loc = month_location_totals(_month) if _month else None
    stock = stock_balances(role, user, month=_month)
    money = money_summary(role, user, month=_month)
    aged = aged_handovers(role, user)
    figures = {"stock": stock, "aged_buckets": aged["buckets"],
               "waiting_total": aged["total_waiting"],
               "hero_chain": _hero_chain(role, user, loc=_loc),
               "balance_captions": _balance_captions(role, user,
                                                    _month),
               "month": _month,
               "month_basis": ("month_activity" if _month
                               else "current"),
               "month_opening": (snapshot_balances(_month, "opening")
                                 if _month else None)}
    # One balance truth on the dashboard too (Sarah item 1).
    try:
        from .custody import custody_payload
        _custody = custody_payload(user, role_override=role,
                                   month=_month)
        figures["balances"] = _custody["balances"]
        figures["totals"] = _custody["totals"]
        figures["stock_by_location"] = _custody["stock_by_location"]
        if role != "production":
            figures["bran"] = stock.get("bran") or {
                "balances": [r for r in _custody["stock_by_location"]
                             if r["key"] == "bran_bags"]}
    except Exception:
        pass
    if role == "sales_manager":
        if _month:
            _tot0 = figures.get("totals") or {}
            figures["sm_liability"] = {
                "packs": _s(_dec(_tot0.get("packs_in_hand"))),
                "amount": _tot0.get("money_total"),
                "price": None, "month": _month,
                "basis": "month_activity"}
        else:
            figures["sm_liability"] = _sm_liability(user)
        _tot = figures.get("totals") or {}
        figures["sm_figures"] = {
            "gross_sold": _tot.get("gross_sold_money"),
            "sold_still_held": _tot.get("sold_still_held"),
            "cash_to_send": _tot.get("cash_to_send"),
            "money_pending": _tot.get("money_pending"),
            "commission_retained": _tot.get("commission_retained"),
            "owes_company": _tot.get("owes_company"),
            "expected_goods": _tot.get("total_expected_goods_money"),
            "packs_in_hand": _tot.get("packs_in_hand")}
    # Dashboard stages (2026-12-29c 1/2): every stage present;
    # role-relevant stages carry the figure, others value=null so
    # the app shows a dash -- never a "Not shown" string.
    _all_stages = _hero_chain("md", user, True, loc=_loc)
    _relevant = {st["stage"] for st in figures["hero_chain"]}
    if role in ("raw_store", "gm", "md"):
        _relevant.add("with_cleaners")
    _stages = []
    for _st in _all_stages:
        _row = dict(_st)
        if _st["stage"] not in _relevant:
            _row.update({"value": None, "total": None, "maize": None,
                         "wheat": None, "available": None,
                         "pending": None, "relevant": False})
        else:
            _row["relevant"] = True
        _stages.append(_row)
    figures["dashboard_stages"] = _stages
    figures["stages"] = _stages
    _wc = next((st for st in _all_stages
                if st["stage"] == "with_cleaners"), None)
    figures["with_cleaners"] = _wc
    _bran_stage = next((st for st in _all_stages
                        if st["stage"] == "bran"), None)
    if role != "production":
        figures["bran_stage"] = _bran_stage
        if isinstance(figures.get("bran"), dict) and _bran_stage:
            figures["bran"].update({
                "maize": _bran_stage["maize"],
                "wheat": _bran_stage["wheat"],
                "pending": _bran_stage["pending"],
                "pending_maize": _bran_stage["pending_maize"],
                "pending_wheat": _bran_stage["pending_wheat"],
                "available": _bran_stage["available"]})
    try:
        from .notifications import needs_action_count, unread_count
        figures["unread_count"] = unread_count(user.pk)
        figures["needs_action_count"] = needs_action_count(user.pk)
    except Exception:
        pass
    if role in ("md", "gm"):
        figures["md_totals"] = _md_totals(role, user, month=_month)
        figures["owed_to_company"] = owed_to_company(month=_month)
        if _month:
            _b = _pm(_month)
            figures["sales_by_channel"] = sales_channel_totals(
                _b[0], _b[1])
        else:
            figures["sales_by_channel"] = sales_channel_totals()
    if money:
        figures["money"] = money
    uid = user.pk
    _mflt = {}
    if _month:
        _b = _pm(_month)
        _mflt = {"date__gte": _b[0], "date__lte": _b[1]}
    if role == "raw_store":
        figures["mine"] = {
            "receipts_today": _count(_m("procurement.RawMaterialReceipt"), received_by_id=uid, **({"date": today} if not _month else _mflt)),
            "cleaning_jobs_open": _count(_m("bag_stock.CleaningJob"), issued_by_id=uid, status="in_progress"),
            "transfers_waiting": _count(_m("bag_stock.ProductionTransfer"), sent_by_id=uid, status="pending")}
    elif role == "production":
        figures["mine"] = {
            "incoming_waiting": _count(_m("bag_stock.ProductionTransfer"), recipient_id=uid, status="pending"),
            "milling_today": _count(_m("bag_stock.MillingRecord"), officer_id=uid, **({"date": today} if not _month else _mflt)),
            "packaging_today": _count(_m("bag_stock.PackagingRecord"), officer_id=uid, **({"date": today} if not _month else _mflt)),
            "finished_waiting": _count(_m("bag_stock.FinishedHandover"), sent_by_id=uid, status__in=("pending", "partial", "disputed"))}
    elif role == "finished_store":
        figures["mine"] = {
            "incoming_waiting": _count(_m("bag_stock.FinishedHandover"), recipient_id=uid, status__in=("pending", "partial", "disputed")),
            "warehouse_waiting": _count(_m("finished_store.WarehouseDelivery"), recorded_by_id=uid, status="pending"),
            "sales_handovers_waiting": _count(_m("bag_stock.SalesGoodsHandover"), sent_by_id=uid, status="pending")}
    elif role == "sales_manager":
        figures["mine"] = {
            "incoming_waiting": _count(_m("bag_stock.SalesGoodsHandover"), recipient_id=uid, status="pending"),
            "disputed": _count(_m("bag_stock.SalesGoodsHandover"), recipient_id=uid, status="disputed"),
            "sales_today": _count(_m("commerce.ReportedSale"), recorded_by_id=uid, **({"date": today} if not _month else _mflt)),
            "money_waiting": _count(_m("commerce.MoneyHandover"), sender_id=uid, status="pending"),
            "customer_outstanding": (money.get("customer_owed_total") if _month and isinstance(money, dict) else customer_balances(role, user)["total_outstanding"])}
    elif role in ("gm", "md"):
        figures["oversight"] = oversight_counts(role, user)
    # Month sales: the selected month's recorded sales (current
    # month to date when none chosen). Past-month balances/cards
    # above are that month's activity (month_scope semantics).
    try:
        from .changes_20261230 import current_month, parse_month
        _bounds = parse_month(month) if month else None
        _mstart = _bounds[0] if _bounds else today.replace(day=1)
        _mend = _bounds[1] if _bounds else today
        _rep = _m("commerce.ReportedSale")
        _dir = _m("sales.DirectSalePayment")
        _team = _m("sales.SalesResult")
        _wp = _m("api_v1.WarehousePayment")
        def _agg2(model, f1, f2, **flt):
            if model is None:
                return Decimal("0"), Decimal("0")
            qs = model.objects.filter(date__gte=_mstart, date__lte=_mend, **flt)
            if role not in ("md", "gm"):
                qs = qs.filter(recorded_by_id=user.pk)
            row = qs.aggregate(a=Sum(f1), b=Sum(f2))
            return _dec(row["a"]), _dec(row["b"])
        _rp, _ra = _agg2(_rep, "packs", "total")
        _dp, _da = _agg2(_dir, "qty_sold", "total_sale_value",
                         status__in=DIRECT_SALE_STATUSES)
        _tp, _ta = _agg2(_team, "qty_sold", "gross_value", is_corrected=False)
        if role in ("md", "gm"):
            _wpk, _wa = _warehouse_period(_mstart, _mend)
            _bran_bags, _bran_amt = _bran_period(_mstart, _mend)
        else:
            _wpk = _wa = _bran_bags = _bran_amt = Decimal("0")
        _channels = {
            "reported": {"packs": _s(_rp), "amount": _s(_ra)},
            "direct": {"packs": _s(_dp), "amount": _s(_da)},
            "team": {"packs": _s(_tp), "amount": _s(_ta)},
            "warehouse": {"packs": _s(_wpk), "amount": _s(_wa)},
            "bran": {"bags": _s(_bran_bags), "packs": "0.00",
                     "amount": _s(_bran_amt), "unit": "bags"},
        }
        # Packs exclude bran bags; amount includes bran received.
        _mpacks = _rp + _dp + _tp + _wpk
        _mamount = _ra + _da + _ta + _wa + _bran_amt
        figures["month"] = _bounds[2] if _bounds else current_month(today)
        figures["month_sales"] = {"packs": _s(_mpacks),
                                  "amount": _s(_mamount),
                                  "bran_bags": _s(_bran_bags),
                                  "by_channel": _channels,
                                  "basis": SALES_BASIS}
        figures["month_sales_total"] = _s(_mamount)
        figures["month_sales_packs"] = _s(_mpacks)
    except Exception:
        pass
    if role in ("md", "gm"):
        # 2026-12-29d 1/6: every MD/GM card figure in this one
        # response -- flattened to the top level (no card shows
        # Unknown because its field was nested elsewhere) plus a
        # cards object with maize/wheat/available/pending per card.
        for _k, _v in (figures.get("md_totals") or {}).items():
            figures.setdefault(_k, _v)
        from .corrections_20261229d import md_cards
        figures["cards"] = md_cards(figures)
        # Canonical deduped card list (Sarah 2027-01-02): one card
        # per key -- company_packs appears exactly once. Screens
        # should render this list, not balances+cards+stages merged
        # (which duplicated the same packs under several keys).
        figures["dashboard_cards"] = [
            {"key": _k, **_v} for _k, _v in figures["cards"].items()]
        _seen = set(); _deduped = []
        for _b in figures.get("balances") or []:
            _uk = _b.get("unique_key") or (
                f"{_b.get('key')}_{_b.get('material')}")
            if _uk in _seen:
                continue
            _seen.add(_uk); _deduped.append(_b)
        figures["balances"] = _deduped
    return figures


def _period_bounds(params, today, week_start):
    # Month filter (2026-12-30): ?month=YYYY-MM wins, past months
    # remain available with their own totals.
    _month = (params or {}).get("month")
    if _month:
        from .changes_20261230 import parse_month
        _b = parse_month(_month)
        if _b:
            return f"month:{_b[2]}", _b[0], min(_b[1], today) \
                if _b[0] <= today <= _b[1] else _b[1]
    period = str((params or {}).get("period") or "today").lower()
    if period in ("daily", "today", "day"):
        return "today", today, today
    if period in ("yesterday",):
        return "yesterday", today - timedelta(days=1), today - timedelta(days=1)
    if period in ("weekly", "week", "this_week"):
        return "week", week_start, today
    if period in ("last_week", "lastweek"):
        return "last_week", week_start - timedelta(days=7), week_start - timedelta(days=1)
    if period in ("monthly", "month", "this_month"):
        return "month", today.replace(day=1), today
    if period == "custom":
        def _d(*keys):
            for k in keys:
                if (params or {}).get(k):
                    return date.fromisoformat(str(params[k])[:10])
            return None
        start = _d("start", "date_from", "from", "period_start")
        end = _d("end", "date_to", "to", "period_end")
        if start and end:
            if end < start:
                start, end = end, start
            return "custom", start, end
        return "today", today, today
    if period == "all":
        return "all", None, None
    return "today", today, today


def _my_targets(user, role):
    try:
        from .target_rewards import target_out
        Target = _m("pricing.SalesTarget")
        if Target is None or user is None:
            return []
        return [target_out(o, role) for o in Target.objects.filter(
            sales_manager_id=user.pk).order_by("-id")[:20]]
    except Exception:
        return []


def report_figures(path, user, role, params=None):
    params = params or {}
    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    _period_name, _p_start, _p_end = _period_bounds(params, today, week_start)
    _extras = lambda: _report_extras(_p_start, _p_end, user, role)
    _period_meta = {"period": _period_name,
                    "period_start": _p_start.isoformat() if _p_start else None,
                    "period_end": _p_end.isoformat() if _p_end else None}
    Reported = _m("commerce.ReportedSale"); Direct = _m("sales.DirectSalePayment")
    Milling = _m("bag_stock.MillingRecord"); Packaging = _m("bag_stock.PackagingRecord")
    Delivery = _m("finished_store.WarehouseDelivery")
    _rflt = {}
    if _p_start:
        _rflt["date__gte"] = _p_start
    if _p_end:
        _rflt["date__lte"] = _p_end
    _rmonth = (params or {}).get("month")
    if "weekly" in path:
        _ws, _we = ((_p_start, _p_end) if _rmonth
                    else (week_start, today))
        return {"week_start": _ws.isoformat(),
                "week_end": _we.isoformat(),
                "month": _rmonth,
                "reported_sales_total": _s(_sum(
                    Reported, "total", date__gte=_ws, date__lte=_we)),
                "reported_sales_count": _count(
                    Reported, date__gte=_ws, date__lte=_we),
                "direct_sales_total": _s(_sum(
                    Direct, "total_sale_value",
                    date__gte=_ws, date__lte=_we,
                    status__in=DIRECT_SALE_STATUSES)),
                "sales_by_channel": sales_channel_totals(_ws, _we),
                "sales_total": sales_channel_totals(
                    _ws, _we)["total_amount"],
                "sales_packs": sales_channel_totals(
                    _ws, _we)["total_packs"],
                "sales_basis": SALES_BASIS,
                "packs_produced": _s(_sum(
                    Packaging, "packs", date__gte=_ws, date__lte=_we)),
                "money": money_summary(role, user, month=_rmonth),
                **period_handovers(_ws, _we, user=user, role=role),
                "factory": factory_activity(_ws, _we,
                                            user=user, role=role)}
    if "sales-manager" in path:
        uid = user.pk
        from .custody import custody_payload, commission_by_material
        _custody = custody_payload(user, role_override="sales_manager",
                                   month=_rmonth)
        _tot = _custody["totals"]
        # One period definition for every figure (2026-12-29c 12);
        # period figures and all-time figures are labelled as such.
        _start, _end = _p_start, _p_end
        Goods = _m("bag_stock.SalesGoodsHandover")
        Money = _m("commerce.MoneyHandover")
        Receipt = _m("commerce.MoneyHandoverReceipt")
        Team = _m("sales.SalesResult")
        def _in_period(model, field, **flt):
            if _start:
                flt["date__gte"] = _start
            if _end:
                flt["date__lte"] = _end
            return _sum(model, field, **flt)
        def _goods_received(mat=None):
            flt = {"recipient_id": uid}
            if mat:
                flt["material"] = mat
            return _in_period(Goods, "received_packs", **flt)
        def _goods_received_all(mat=None):
            flt = {"recipient_id": uid}
            if mat:
                flt["material"] = mat
            return _sum(Goods, "received_packs", **flt)
        _comm = commission_by_material(user, "sales_manager")
        _comm_period = {m: Decimal("0") for m in ("maize", "wheat")}
        for m in ("maize", "wheat"):
            _comm_period[m] = (
                _in_period(Reported, "commission_amount",
                           recorded_by_id=uid, material=m)
                + _in_period(Team, "commission_amount",
                             recorded_by_id=uid, material_type=m,
                             is_corrected=False))
        _money_sent_period = _in_period(
            Money, "amount", sender_id=uid,
            status__in=("pending", "confirmed", "review"))
        _money_sent_all = _sum(
            Money, "amount", sender_id=uid,
            status__in=("pending", "confirmed", "review"))
        _money_confirmed = _sum(Receipt, "amount",
                                handover__sender_id=uid)
        _packs_sold = (
            _in_period(Reported, "packs", recorded_by_id=uid)
            + _in_period(Team, "qty_sold", recorded_by_id=uid,
                         is_corrected=False))
        _packs_returned = _in_period(
            Team, "qty_returned", recorded_by_id=uid,
            is_corrected=False)
        return {"reported_sales_total": _s(_in_period(
                    Reported, "total", recorded_by_id=uid)),
                "reported_sales_count": _count(
                    Reported, recorded_by_id=uid, **_rflt),
                "packs_received": _s(_goods_received()),
                "goods_received_packs": _s(_goods_received()),
                "goods_received_by_material": {
                    m: _s(_goods_received(m))
                    for m in ("maize", "wheat")},
                "goods_received_all_time": _s(_goods_received_all()),
                "goods_received_all_time_by_material": {
                    m: _s(_goods_received_all(m))
                    for m in ("maize", "wheat")},
                "packs_sold": _s(_packs_sold),
                "packs_returned": _s(_packs_returned),
                "packs_in_hand": _tot.get("packs_in_hand"),
                "packs_by_material": _tot.get("packs_by_material"),
                "total_packs": _tot.get("total_packs"),
                "money_sent": _s(_money_sent_period),
                "money_sent_all_time": _s(_money_sent_all),
                "money_confirmed": _s(_money_confirmed),
                "money_pending": _tot.get("money_pending"),
                "money_owing": _tot.get("cash_to_send"),
                "still_owing": _tot.get("cash_to_send"),
                "cash_to_send": _tot.get("cash_to_send"),
                "expected_goods_owed": _tot.get("expected_goods_owed"),
                "owes_company": _tot.get("owes_company"),
                "commission_by_material": {
                    m: _s(_comm_period[m] if _rmonth else _comm[m])
                    for m in ("maize", "wheat")},
                "commission_maize": _s(
                    _comm_period["maize"] if _rmonth else _comm["maize"]),
                "commission_wheat": _s(
                    _comm_period["wheat"] if _rmonth else _comm["wheat"]),
                "commission_total": _s(sum(
                    (_comm_period if _rmonth else _comm).values())),
                "commission_period_by_material": {
                    m: _s(_comm_period[m]) for m in ("maize", "wheat")},
                "customer_outstanding": customer_balances(role, user)["total_outstanding"],
                "balances": _custody["balances"],
                "totals": _tot,
                "gross_sold": _tot.get("gross_sold_money"),
                "commission_retained": _tot.get("commission_retained"),
                "my_report": {
                    "goods_received_packs": _s(_goods_received()),
                    "packs_received": _s(_goods_received()),
                    "packs_sold": _s(_packs_sold),
                    "sold_packs": _s(_packs_sold),
                    "money_sent": _s(_money_sent_period),
                    "money_sent_to_gm": _s(_money_sent_period),
                    "sent_to_gm": _s(_money_sent_period),
                    "still_owing": _tot.get("cash_to_send"),
                    "still_owing_you": customer_balances(
                        role, user)["total_outstanding"],
                    "customers_owing": customer_balances(
                        role, user)["total_outstanding"],
                    "outstanding_balance": customer_balances(
                        role, user)["total_outstanding"],
                    "commission_by_material": {
                        m: _s(_comm[m]) for m in ("maize", "wheat")},
                },
                "still_owing_you": customer_balances(
                    role, user)["total_outstanding"],
                "money_sent_to_gm": _s(_money_sent_period),
                "sold_packs": _s(_packs_sold),
                **_period_meta, **_extras(),
                "targets": _my_targets(user, role)}
    # Premium report pages (item 8): each dedicated endpoint returns
    # its own curated, period/month-scoped payload from
    # premium_reports; legacy keys are kept alongside for older
    # clients. Company flow / money trail no longer fall through to
    # the generic report summary.
    if path.endswith("/reports/company-flow/"):
        from .premium_reports import company_flow
        return company_flow(params)
    if path.endswith("/reports/money-trail/"):
        from .premium_reports import money_trail
        return money_trail(params, role=role)
    if path.endswith("/reports/sales/"):
        from .premium_reports import sales_report
        return {**sales_report(params),
                "reported_sales_total": _s(_sum(Reported, "total",
                                                **_rflt)),
                "reported_sales_count": _count(Reported, **_rflt),
                "direct_sales_total": _s(_sum(
                    Direct, "total_sale_value",
                    status__in=DIRECT_SALE_STATUSES, **_rflt)),
                "direct_balance_owed": _s(_sum(
                    Direct, "balance",
                    status__in=DIRECT_SALE_STATUSES, **_rflt)),
                "customer_outstanding": (
                    owed_to_company(month=_rmonth)["with_customers"]
                    if _rmonth else
                    customer_balances(role, user)["total_outstanding"]),
                "sales_by_channel": sales_channel_totals(
                    _p_start, _p_end),
                "sales_by_channel_all_time": sales_channel_totals(),
                "owed_to_company": owed_to_company(month=_rmonth),
                "sales_total": sales_channel_totals(
                    _p_start, _p_end)["total_amount"],
                "sales_packs": sales_channel_totals(
                    _p_start, _p_end)["total_packs"]}
    if "production" in path:
        from .premium_reports import production_report
        return {**production_report(params),
                "bags_milled": _s(_sum(Milling, "bags", **_rflt)),
                "powder_kg": _s(_sum(Milling, "powder_kg", **_rflt)),
                "packs_produced": _s(_sum(Packaging, "packs", **_rflt)),
                "milling_waiting_review": _count(
                    Milling, review_status="needs_review", **_rflt),
                "packaging_waiting_review": 0,  # packaging tier removed: always normal
                "stock": stock_balances(
                    role, user, month=_rmonth).get("production", {})}
    if "deliveries" in path:
        from .premium_reports import deliveries_report
        return {**deliveries_report(params),
                "pending": _count(Delivery, status="pending", **_rflt),
                "accepted": _count(Delivery, status="accepted",
                                   **_rflt),
                "rejected": _count(Delivery, status="rejected",
                                   **_rflt),
                "quantity_accepted": _s(_sum(
                    Delivery, "received_quantity", **_rflt))}
    if "monthly" in path:
        from .changes_20261230 import (parse_month, current_month,
                                       ensure_month_rollover,
                                       month_summary)
        ensure_month_rollover(today)
        _b = parse_month(params.get("month")) or \
            parse_month(current_month(today))
        month_start, month_end, _mk = _b
        _end = min(month_end, today) if month_start <= today else month_end
        return {"month": _mk, "month_start": month_start.isoformat(),
                "month_end": month_end.isoformat(),
                "reported_sales_total": _s(_sum(Reported, "total", date__gte=month_start, date__lte=_end)),
                "direct_sales_total": _s(_sum(Direct, "total_sale_value", date__gte=month_start, date__lte=_end, status__in=DIRECT_SALE_STATUSES)),
                "sales_by_channel": sales_channel_totals(month_start, _end),
                "sales_basis": SALES_BASIS,
                "packs_produced": _s(_sum(Packaging, "packs", date__gte=month_start, date__lte=_end)),
                # GM expenses forbidden completely (2026-12-30d).
                "expenses_approved": (None if role == "gm" else
                    _s(_sum(_m("pricing.OperationalExpense"), "amount",
                            status__in=("approved", "pending"),
                            date__gte=month_start,
                            date__lte=_end))),
                "summary": (month_summary(_mk) if role != "gm" else {
                    "month": _mk,
                    "revenue_total": month_summary(_mk)["revenue_total"],
                    "revenue": month_summary(_mk)["revenue"]}),
                **period_handovers(month_start, _end, user=user, role=role),
                "factory": factory_activity(month_start, _end,
                                            user=user, role=role)}
    if "daily" in path:
        on = today
        raw_date = (params or {}).get("date")
        if raw_date:
            try:
                from datetime import date as _date
                on = _date.fromisoformat(str(raw_date)[:10])
            except ValueError:
                on = today
        out = {"date": on.isoformat(),
               "reported_sales_count": _count(Reported, date=on),
               "packs_produced": _s(_sum(Packaging, "packs", date=on)),
               "raw_bags_received": _s(_sum(
                   _m("procurement.RawMaterialReceipt"), "num_bags", date=on))}
        # Owner 2026-12-26: MD daily report includes every handover
        # sent/accepted/rejected that day, all types, with
        # sender/receiver/material/quantity/status.
        out.update(daily_handovers(on, user=user, role=role))
        try:
            from .models import ApiRecord as _AR2
            out["no_activity"] = [
                {"id": r.pk, "owner_id": r.owner_id,
                 "owner_role": r.owner_role,
                 "date": (r.payload or {}).get("date"),
                 "created_at": r.created_at.isoformat()
                 if r.created_at else None}
                for r in _AR2.objects.filter(kind="daily-records")[:500]
                if str((r.payload or {}).get("date") or "")[:10]
                == on.isoformat()]
        except Exception:
            out["no_activity"] = []
        out.update(_extras())
        out["factory"] = factory_activity(on, on, user=user, role=role)
        return out
    # company-flow / reports index = report summary. Owner
    # 2026-12-26: handovers live here (daily/weekly/monthly/all),
    # visible to MD and GM — not a separate daily report.
    # Owner 2026-12-27: opens on today; week/month/custom options.
    # "all" stays available for older clients that ask for it.
    params = params or {}
    if params.get("month"):
        from .changes_20261230 import parse_month as _pm
        _b = _pm(params["month"])
        if _b:
            summary = report_summary(_b[0], _b[1], user, role, params)
            return {"period": f"month:{_b[2]}", "month": _b[2],
                    "period_start": _b[0].isoformat(),
                    "period_end": _b[1].isoformat(),
                    "period_options": ["today", "week", "month",
                                       "custom"],
                    "stock": stock_balances(role, user,
                                            month=_b[2]),
                    "money": money_summary(role, user, month=_b[2]),
                    "month_basis": "month_activity",
                    "aged_buckets": aged_handovers(role, user)["buckets"],
                    **period_handovers(_b[0], _b[1], user=user,
                                       role=role),
                    **summary}
    period = str(params.get("period") or "today").lower()
    error = None
    if period in ("daily", "today", "day"):
        period, start, end = "today", today, today
    elif period in ("weekly", "week"):
        period, start, end = "week", week_start, today
    elif period in ("monthly", "month"):
        period, start, end = "month", today.replace(day=1), today
    elif period == "custom":
        def _d(*keys):
            for k in keys:
                if params.get(k):
                    return date.fromisoformat(str(params[k])[:10])
            return None
        try:
            start = _d("start", "date_from", "from", "period_start")
            end = _d("end", "date_to", "to", "period_end")
            if start is None or end is None:
                raise ValueError("missing")
            if end < start:
                start, end = end, start
        except ValueError:
            period, start, end = "today", today, today
            error = "Choose a valid start and end date."
    elif period == "all":
        start, end = None, None
    else:
        period, start, end = "today", today, today
    summary = report_summary(start, end, user, role, params)
    out = {"period": period,
           "period_start": start.isoformat() if start else None,
           "period_end": end.isoformat() if end else None,
           "period_options": ["today", "week", "month", "custom"],
           "stock": stock_balances(role, user),
           "money": money_summary(role, user),
           "aged_buckets": aged_handovers(role, user)["buckets"],
           **period_handovers(start, end, user=user, role=role),
           **summary}
    if error:
        out["error"] = error
    return out


# ------------------------------------------- full factory summary ----
# Owner 2026-12-26: MD and GM see report summaries of ALL factory
# activity (daily/weekly/monthly/all), not only sales/handovers.

_SECTION_SPECS = [
    # key, model, date field, material field, actor id fields, sum fields,
    # extra row fields
    ("raw_receipts", "procurement.RawMaterialReceipt", "date",
     "material_type", ("received_by_id",), ("num_bags", "total_cost"),
     ("supplier", "cost_status")),
    ("cleaning_jobs", "bag_stock.CleaningJob", "date", "material",
     ("issued_by_id",), ("issued_bags", "remaining_input_bags"),
     ("cleaner",)),
    ("cleaning_returns", "bag_stock.CleaningReturn", "date", None,
     ("received_by_id",), ("clean_bags", "input_bags_accounted"),
     ("job_id", "is_final")),
    ("clean_to_production", "bag_stock.ProductionTransfer", "date",
     "material", ("sent_by_id", "recipient_id"), ("bags",), ()),
    ("milling", "bag_stock.MillingRecord", "date", "material",
     ("officer_id",), ("bags", "powder_kg"), ("review_status",)),
    ("packaging", "bag_stock.PackagingRecord", "date", "material",
     ("officer_id",), ("packs", "powder_used_kg"), ("review_status",)),
    ("finished_handovers", "bag_stock.FinishedHandover", "date",
     "material", ("sent_by_id", "recipient_id"),
     ("packs", "received_packs", "returned_packs"), ()),
    ("sales_handovers", "bag_stock.SalesGoodsHandover", "date",
     "material", ("sent_by_id", "recipient_id"), ("packs",), ()),
    ("team_distributions", "sales.SalesDistributionRecord", "date",
     "material_type", ("recorded_by_id",),
     ("qty_given", "expected_return"), ("sales_person_id",)),
    ("team_results", "sales.SalesResult", "date", "material_type",
     ("recorded_by_id",),
     ("qty_sold", "qty_returned", "gross_value", "amount_returned",
      "net_due_to_company"), ("sales_person_id",)),
    ("reported_sales", "commerce.ReportedSale", "date", "material",
     ("recorded_by_id",),
     ("packs", "total", "commission_amount", "expected_company_amount"),
     ("buyer",)),
    ("direct_sales", "sales.DirectSalePayment", "date", "material_type",
     ("recorded_by_id",),
     ("qty_sold", "total_sale_value", "amount_received_cash",
      "amount_received_transfer", "balance"),
     ("buyer_name", "payment_type")),
    ("money_handovers", "commerce.MoneyHandover", "date", None,
     ("sender_id", "recipient_id"),
     ("amount", "expected_amount", "variance_amount"),
     ("route", "method", "confirmation_flag")),
    ("bran_receipts", "production.BranReceipt", "date", "material_type",
     ("received_by_id",), ("qty_sacks",), ()),
    ("bran_collections", "api_v1.BranCollection", "created_at",
     "material", ("recorded_by_id", "confirmed_by_id"),
     ("bags", "amount_paid"), ("customer_name", "payment_status")),
    ("bran_sales", "production.BrandSale", "date", "material_type",
     ("recorded_by_id",),
     ("qty_sacks", "total_amount", "amount_cash", "amount_transfer"),
     ("buyer_name",)),
    ("expenses", "pricing.OperationalExpense", "date", None,
     ("recorded_by_id",), ("amount",), ("description",)),
    ("warehouse_deliveries", "finished_store.WarehouseDelivery", "date",
     "material_type", ("recorded_by_id",), ("quantity",),
     ("supply_to", "driver_name", "driver_phone", "state",
      "warehouse_name", "delivery_name")),
    ("store_counts", "bag_stock.FinishedStoreCount", "created_at",
     "material", ("recorded_by_id",), ("counted_packs",), ("scope",)),
    ("corrections", "api_v1.RecordCorrection", "created_at", None,
     ("requested_by_id",), (), ("resource", "record_id")),
    ("money_corrections", "commerce.MoneyCorrectionRequest",
     "created_at", None, ("requested_by_id",), (), ("handover_id",)),
]


def _section(spec, start, end, user, role, cache):
    (key, label, date_field, mat_field, actor_fields, sum_fields,
     extra) = spec
    model = _m(label)
    out = {"count": 0, "totals": {f: "0.00" for f in sum_fields},
           "by_material": {}, "by_status": {}, "rows": []}
    if model is None:
        return out
    qs = model.objects.all()
    # Sales basis in report sections too: corrected team results
    # and non-completed direct sales never enter count/totals/rows.
    if key == "team_results":
        qs = qs.filter(is_corrected=False)
    if key == "direct_sales":
        qs = qs.filter(status__in=DIRECT_SALE_STATUSES)
    lookup = date_field + ("__date" if date_field.endswith("_at") else "")
    if start:
        qs = qs.filter(**{lookup + "__gte": start})
    if end:
        qs = qs.filter(**{lookup + "__lte": end})
    if role not in ("md", "gm") and user is not None and actor_fields:
        from django.db.models import Q
        q = Q()
        for f in actor_fields:
            q |= Q(**{f: user.pk})
        qs = qs.filter(q)
    out["count"] = qs.count()
    for f in sum_fields:
        out["totals"][f] = _s(qs.aggregate(t=Sum(f))["t"])
    if mat_field:
        for mat in ("maize", "wheat"):
            sub = qs.filter(**{mat_field: mat})
            out["by_material"][mat] = {
                "count": sub.count(),
                **{f: _s(sub.aggregate(t=Sum(f))["t"])
                   for f in sum_fields}}
    field_names = {f.name for f in model._meta.fields}
    if "status" in field_names:
        for row in qs.values("status").annotate(c=Count("id")):
            out["by_status"][row["status"] or ""] = row["c"]
    for obj in qs.order_by("-pk")[:200]:
        d = getattr(obj, date_field, None)
        row = {"id": obj.pk,
               "date": (d.date().isoformat() if hasattr(d, "date")
                        else d.isoformat() if d else None),
               "material": (getattr(obj, mat_field, None)
                            if mat_field else
                            getattr(getattr(obj, "job", None),
                                    "material", None)),
               "status": getattr(obj, "status", "") or "",
               "actor": _person(getattr(obj, actor_fields[0], None),
                                cache,
                                getattr(obj, "created_at", None)
                                or (d if hasattr(d, "hour") else None))
               if actor_fields else None}
        for f in sum_fields:
            row[f] = _s(getattr(obj, f, 0))
        for f in extra:
            v = getattr(obj, f, "")
            if f == "warehouse_name" and not str(v or "").strip():
                v = getattr(obj, "display_warehouse_name", "") or ""
            row[f] = v if isinstance(v, (str, int, bool)) or v is None \
                else str(v)
        out["rows"].append(row)
    return out



# --------------------------------------- report summary redesign ----
# Owner 2026-12-27: report summary opens on today (week/month/custom
# options), summary cards on top (maize/wheat separate), tapping a card
# opens its records, history grouped by date (collapsed), search +
# filters (role/material/record type/status), ~20 records per page
# with next/previous, record tap opens its receipt. Totals cover the
# whole selected period / filtered set, never only the current page.

_SECTION_RESOURCE = {
    "raw_receipts": "raw-receipts", "cleaning_jobs": "cleaning-jobs",
    "cleaning_returns": "cleaning-jobs",
    "clean_to_production": "production-handovers",
    "milling": "milling-records", "packaging": "packaging-records",
    "finished_handovers": "finished-handovers",
    "sales_handovers": "sales-handovers",
    "team_distributions": "distributions", "team_results": "distributions",
    "reported_sales": "reported-sales", "direct_sales": "direct-sales",
    "money_handovers": "money-handovers", "bran_receipts": "bran",
    "bran_collections": "bran-collections", "bran_sales": "bran",
    "expenses": "expenses", "warehouse_deliveries": "warehouse-deliveries",
    "store_counts": "store-counts", "corrections": "record-corrections",
    "money_corrections": "corrections",
}
_SECTION_LABEL = {
    "raw_receipts": "Raw purchase", "cleaning_jobs": "Sent to clean",
    "cleaning_returns": "Clean bags received",
    "clean_to_production": "Clean to production", "milling": "Milling",
    "packaging": "Packaging", "finished_handovers": "Finished handover",
    "sales_handovers": "Sales handover",
    "team_distributions": "Given to team", "team_results": "Team sales",
    "reported_sales": "Sale", "direct_sales": "Direct sale",
    "money_handovers": "Money handover", "bran_receipts": "Bran received",
    "bran_collections": "Bran collection", "bran_sales": "Bran sale",
    "expenses": "Expense", "warehouse_deliveries": "Warehouse delivery",
    "store_counts": "Store count", "corrections": "Correction",
    "money_corrections": "Money correction",
}
_CATEGORIES = {
    "purchases": ("raw_receipts",),
    "production": ("cleaning_jobs", "cleaning_returns",
                   "clean_to_production", "milling", "packaging"),
    "sales": ("team_distributions", "team_results", "reported_sales",
              "direct_sales", "bran_collections", "bran_sales"),
    "expenses": ("expenses",),
    "stock": ("finished_handovers", "sales_handovers",
              "warehouse_deliveries", "store_counts", "bran_receipts"),
    "handovers": ("clean_to_production", "finished_handovers",
                  "sales_handovers", "money_handovers",
                  "warehouse_deliveries", "bran_collections"),
    "money": ("money_handovers",),
    "corrections": ("corrections", "money_corrections"),
}
_ROLE_ALIASES = {"manager": "gm", "general_manager": "gm",
                 "procurement": "raw_store", "raw": "raw_store",
                 "finished": "finished_store",
                 "finished_goods_store": "finished_store",
                 "production_officer": "production",
                 "sales": "sales_manager"}


def _report_records(start, end, user, role):
    """Every factory record in the period as one flat, tappable list.
    MD/GM see all; other roles only their own (same scoping as the
    factory sections). No row cap: pagination happens after filters,
    and totals are computed over this whole set."""
    from .serializers import plain_label
    cache = {}
    records = []
    for spec in _SECTION_SPECS:
        (key, label, date_field, mat_field, actor_fields, sum_fields,
         extra) = spec
        if role == "production" and key.startswith("bran"):
            continue
        if role == "gm" and key == "expenses":
            continue  # GM expenses forbidden completely (2026-12-30d)
        model = _m(label)
        if model is None:
            continue
        qs = model.objects.all()
        lookup = date_field + ("__date" if date_field.endswith("_at") else "")
        if start:
            qs = qs.filter(**{lookup + "__gte": start})
        if end:
            qs = qs.filter(**{lookup + "__lte": end})
        if role not in ("md", "gm") and user is not None and actor_fields:
            from django.db.models import Q
            q = Q()
            for f in actor_fields:
                q |= Q(**{f: user.pk})
            qs = qs.filter(q)
        resource = _SECTION_RESOURCE.get(key, key.replace("_", "-"))
        for obj in qs.order_by("-pk").iterator():
            d = getattr(obj, date_field, None)
            day = (d.date() if hasattr(d, "date") and not isinstance(d, date)
                   else d)
            material = (getattr(obj, mat_field, None) if mat_field else
                        getattr(getattr(obj, "job", None), "material", None))
            material = str(material).lower() if material else None
            if key == "direct_sales":
                # Real status: only completed/confirmed count as
                # sales; a legacy pending row is shown as pending.
                status = str(getattr(obj, "status", "") or "completed")
            else:
                status = str(getattr(obj, "status", "") or
                             getattr(obj, "review_status", "") or "recorded")
            actor = (_person(getattr(obj, actor_fields[0], None), cache,
                             getattr(obj, "created_at", None))
                     if actor_fields else None)
            fields = {}
            for f in sum_fields:
                fields[f] = _s(getattr(obj, f, 0))
            for f in extra:
                v = getattr(obj, f, "")
                if f == "warehouse_name" and not str(v or "").strip():
                    v = getattr(obj, "display_warehouse_name", "") or ""
                if role != "md" and f in ("total_cost", "cost_status"):
                    continue
                fields[f] = (v if isinstance(v, (str, int, bool))
                             or v is None else str(v))
            if role != "md":
                fields.pop("total_cost", None)
            name = ""
            for f in ("buyer_name", "buyer", "supplier", "customer_name",
                      "cleaner", "description", "warehouse_name",
                      "supply_to"):
                if fields.get(f):
                    name = str(fields[f]); break
            rec = {
                "id": obj.pk, "record_id": obj.pk,
                "record_type": key, "type": key,
                "type_label": _SECTION_LABEL.get(key, plain_label(key)),
                "resource": resource,
                "receipt_path": f"/api/v1/{resource}/{obj.pk}/",
                "deep_link": f"noor://{resource}/{obj.pk}",
                "reference": getattr(obj, "reference", None) or
                f"{resource[:3].upper()}-{obj.pk}",
                "date": day.isoformat() if day else None,
                "created_at": (obj.created_at.isoformat()
                               if getattr(obj, "created_at", None) else None),
                "material": material,
                "material_label": plain_label(material) if material else None,
                "status": status, "status_label": plain_label(status),
                "actor": actor,
                "actor_name": (actor or {}).get("full_name", ""),
                "actor_role": (actor or {}).get("role"),
                "title": " · ".join(x for x in (
                    _SECTION_LABEL.get(key, plain_label(key)),
                    plain_label(material) if material else "", name) if x),
                "fields": fields,
            }
            if key == "direct_sales":
                owing = Decimal(str(getattr(obj, "balance", 0) or 0))
                rec["payment_status"] = "partial" if owing > 0 else "full"
                rec["payment_status_label"] = "Partial" if owing > 0 else "Full"
                rec["outstanding_balance"] = _s(owing)
                rec["needs_action"] = False
            records.append(rec)
    records.sort(key=lambda r: (r["date"] or "", r["created_at"] or "",
                                r["record_id"]), reverse=True)
    return records


def _stock_by_material():
    from .balances import location_totals
    loc = location_totals()
    out = {}
    for mat in ("maize", "wheat"):
        def _total(key):
            return _s(_dec(loc.get(key, {}).get(mat, {}).get("total")))
        out[mat] = {
            "raw_bags": _total("raw_store_bags"),
            "clean_bags": _total("clean_store_bags"),
            "cleaning_bags": _total("cleaning_bags"),
            "waiting_for_production_bags":
                _total("waiting_for_production_bags"),
            "production_bags": _total("production_bags"),
            "flour_kg": _total("milled_flour"),
            "production_packs": _total("production_packs"),
            "finished_packs": _total("finished_store_packs"),
            "sales_packs": _total("sales_packs"),
            "gm_packs": _total("gm_packs"),
            "team_packs": _total("team_packs"),
            "warehouse_packs": _total("warehouse_packs"),
            "bran_bags": _total("bran_bags"),
            "balances": [loc[k][mat] for k in loc if mat in loc[k]],
        }
    return out


def _summary_cards(factory, role, user, start=None, end=None):
    act = factory["activity"]

    def sec(k):
        return act.get(k, {"count": 0, "totals": {}, "by_material": {}})

    def mat(k, fields):
        out = {}
        for m in ("maize", "wheat"):
            row = sec(k)["by_material"].get(m, {})
            out[m] = {"count": row.get("count", 0),
                      **{f: row.get(f, "0.00") for f in fields}}
        return out

    def merge(*parts):
        out = {}
        for m in ("maize", "wheat"):
            row = {"count": 0}
            for part in parts:
                for k, v in part[m].items():
                    if k == "count":
                        row["count"] += v
                    else:
                        row[k] = _s(Decimal(row.get(k, "0")) + Decimal(v))
            out[m] = row
        return out

    purchases = {"key": "purchases", "label": "Purchases",
                 "count": sec("raw_receipts")["count"],
                 "bags": sec("raw_receipts")["totals"].get("num_bags", "0.00"),
                 "by_material": mat("raw_receipts", ("num_bags",)),
                 "filter": {"category": "purchases"}}
    if role == "md":
        purchases["total_cost"] = sec("raw_receipts")["totals"].get(
            "total_cost", "0.00")
        for m in ("maize", "wheat"):
            purchases["by_material"][m]["total_cost"] = (
                sec("raw_receipts")["by_material"].get(m, {})
                .get("total_cost", "0.00"))
    production = {
        "key": "production", "label": "Production",
        "count": sec("milling")["count"] + sec("packaging")["count"],
        "bags_milled": sec("milling")["totals"].get("bags", "0.00"),
        "flour_kg": sec("milling")["totals"].get("powder_kg", "0.00"),
        "packs": sec("packaging")["totals"].get("packs", "0.00"),
        "by_material": merge(mat("milling", ("bags", "powder_kg")),
                             mat("packaging", ("packs", "powder_used_kg"))),
        "filter": {"category": "production"}}
    rep, direct, team = sec("reported_sales"), sec("direct_sales"), sec("team_results")
    # One sales basis: warehouse results + bran received join the
    # card for MD/GM (factory sales); other roles see own sales.
    if role in ("md", "gm"):
        wh_packs, wh_amount = _warehouse_period(start, end)
        bran_bags, bran_amount = _bran_period(start, end)
        wh_count = _count(_m("api_v1.WarehousePayment"),
                          **_period_flt(start, end))
        bran_count = sec("bran_sales")["count"]
    else:
        wh_packs = wh_amount = bran_bags = bran_amount = Decimal("0")
        wh_count = bran_count = 0
    sales = {
        "key": "sales", "label": "Sales",
        "count": (rep["count"] + direct["count"] + team["count"]
                  + wh_count + bran_count),
        "packs": _s(Decimal(rep["totals"].get("packs", "0"))
                    + Decimal(direct["totals"].get("qty_sold", "0"))
                    + Decimal(team["totals"].get("qty_sold", "0"))
                    + wh_packs),
        "total_value": _s(Decimal(rep["totals"].get("total", "0"))
                          + Decimal(direct["totals"].get("total_sale_value", "0"))
                          + Decimal(team["totals"].get("gross_value", "0"))
                          + wh_amount + bran_amount),
        "warehouse_packs": _s(wh_packs),
        "warehouse_amount": _s(wh_amount),
        "bran_bags": _s(bran_bags),
        "bran_amount": _s(bran_amount),
        "basis": SALES_BASIS if role in ("md", "gm") else
                 "Own reported/team/direct sales in the period.",
        "direct_sales_total": direct["totals"].get("total_sale_value", "0.00"),
        "direct_outstanding_balance": direct["totals"].get("balance", "0.00"),
        "by_material": merge(
            mat("reported_sales", ("packs", "total")),
            mat("direct_sales", ("qty_sold", "total_sale_value", "balance")),
            mat("team_results", ("qty_sold", "gross_value"))),
        "filter": {"category": "sales"}}
    expenses = {"key": "expenses", "label": "Expenses",
                "count": sec("expenses")["count"],
                "amount": sec("expenses")["totals"].get("amount", "0.00"),
                "by_status": sec("expenses").get("by_status", {}),
                "filter": {"category": "expenses"}}
    stock = {"key": "stock", "label": "Stock",
             "count": sec("store_counts")["count"],
             "positions": factory["stock_positions"],
             "by_material": _stock_by_material(),
             "filter": {"category": "stock"}}
    cards = [purchases, production, sales, expenses, stock]
    if role == "gm":
        cards = [c for c in cards if c["key"] != "expenses"]
    return cards


def _report_extras(start, end, user, role):
    """Pass3 report charts/top sellers/owed, from real records in
    the period, on the one sales basis (direct completed/
    confirmed, team not corrected, warehouse results, bran money
    received for MD/GM; retained commission stays in gross).
    Other roles only sales they recorded (fail closed).
    customer_owed_total = unpaid balance on period sales;
    owed_total = owed_to_company_total (components sum to it)."""
    scope_own = role not in ("md", "gm")
    Reported = _m("commerce.ReportedSale")
    Direct = _m("sales.DirectSalePayment")
    Result = _m("sales.SalesResult")
    CustPay = _m("commerce.ReportedCustomerPayment")

    def scoped(model, **extra):
        if model is None:
            return []
        qs = model.objects.filter(**extra)
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        if scope_own and user is not None:
            qs = qs.filter(recorded_by_id=user.pk)
        if model is Result:
            qs = qs.select_related("sales_person")
        return list(qs)

    reported = scoped(Reported)
    direct = scoped(Direct, status__in=DIRECT_SALE_STATUSES)
    team = scoped(Result, is_corrected=False)
    paid_by_sale = {}
    if CustPay is not None and reported:
        for row in CustPay.objects.filter(
                sale_id__in=[s.pk for s in reported]
        ).values("sale_id").annotate(t=Sum("amount")):
            paid_by_sale[row["sale_id"]] = _dec(row["t"])

    by_day = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    by_material = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    # Sales by weekday (Sarah item 33): Mon-Sun aggregated over the
    # whole selected period, maize/wheat/total each, zero-filled.
    by_weekday = {i: {m: [Decimal("0"), Decimal("0")]
                      for m in ("maize", "wheat")} for i in range(7)}
    sellers = {}
    user_names = {}

    def seller_name(user_id):
        if user_id not in user_names:
            User = _m("accounts.User")
            u = (User.objects.filter(pk=user_id).first()
                 if User is not None and user_id else None)
            user_names[user_id] = (
                (getattr(u, "full_name", "") or
                 getattr(u, "username", "") or "Unknown")
                if u else "Unknown")
        return user_names[user_id]

    def add_sale(day, material, packs, amount, seller_key, name):
        packs, amount = _dec(packs), _dec(amount)
        if day:
            by_day[day][0] += packs; by_day[day][1] += amount
        mat = str(material or "unknown").lower()
        by_material[mat][0] += packs; by_material[mat][1] += amount
        if day and mat in ("maize", "wheat"):
            cell = by_weekday[day.weekday()][mat]
            cell[0] += packs; cell[1] += amount
        row = sellers.setdefault(
            seller_key, {"name": name, "packs": Decimal("0"),
                         "amount": Decimal("0")})
        row["packs"] += packs; row["amount"] += amount

    owed_rows = []  # (sale date, buyer, outstanding)
    for s in reported:
        add_sale(s.date, s.material, s.packs, s.total,
                 ("user", s.recorded_by_id),
                 seller_name(s.recorded_by_id))
        owed = _dec(s.total) - paid_by_sale.get(s.pk, Decimal("0"))
        if owed > 0:
            owed_rows.append((s.date, (s.buyer or "").strip(), owed))
    for s in direct:
        add_sale(s.date, s.material_type, s.qty_sold,
                 s.total_sale_value, ("user", s.recorded_by_id),
                 seller_name(s.recorded_by_id))
        if _dec(s.balance) > 0:
            owed_rows.append((s.date, (s.buyer_name or "").strip(),
                              _dec(s.balance)))
    for s in team:
        person = getattr(s, "sales_person", None)
        add_sale(s.date, s.material_type, s.qty_sold, s.gross_value,
                 ("team", s.sales_person_id),
                 getattr(person, "name", "") or "Unknown")
    warehouse_rows = []
    if not scope_own:
        WP = _m("api_v1.WarehousePayment")
        if WP is not None:
            wqs = WP.objects.all()
            if start:
                wqs = wqs.filter(date__gte=start)
            if end:
                wqs = wqs.filter(date__lte=end)
            warehouse_rows = list(wqs)
            for w in warehouse_rows:
                _packs = _dec(getattr(w, "sold_packs", None))
                if not _packs and _dec(getattr(w, "unit_price", None)):
                    _packs = _dec(w.amount) / _dec(w.unit_price)
                add_sale(w.date, getattr(w, "material", "") or "unknown",
                         _packs, w.amount,
                         ("warehouse", getattr(w, "warehouse_name", "")),
                         getattr(w, "warehouse_name", "") or "Warehouse")
    bran_rows = []
    if not scope_own:
        BranSale = _m("production.BrandSale")
        if BranSale is not None:
            bqs = BranSale.objects.all()
            if start:
                bqs = bqs.filter(date__gte=start)
            if end:
                bqs = bqs.filter(date__lte=end)
            bran_rows = list(bqs)
            for b in bran_rows:
                # Amount = money received; packs stay 0 (bags are
                # not packs) so chart packs match the Sales card.
                add_sale(b.date, b.material_type, Decimal("0"),
                         _dec(b.amount_cash)
                         + _dec(b.amount_transfer),
                         ("bran", b.buyer_name or ""),
                         b.buyer_name or "Bran buyer")

    days = sorted(by_day)
    if start and end and (end - start).days <= 92:
        days = [start + timedelta(days=i)
                for i in range((end - start).days + 1)]
    sales_by_day = [{"date": d.isoformat(),
                     "packs": _s(by_day[d][0]),
                     "amount": _s(by_day[d][1])} for d in days]
    share = [{"material": m, "packs": _s(by_material[m][0]),
              "amount": _s(by_material[m][1])}
             for m in ("maize", "wheat") if m in by_material]
    share += [{"material": m, "packs": _s(v[0]), "amount": _s(v[1])}
              for m, v in sorted(by_material.items())
              if m not in ("maize", "wheat")]

    funnel_specs = (
        ("raw", "procurement.RawMaterialReceipt", ("received_by_id",)),
        ("clean", "bag_stock.CleaningJob", ("issued_by_id",)),
        ("production", "bag_stock.ProductionTransfer",
         ("sent_by_id", "recipient_id")),
        ("mill", "bag_stock.MillingRecord", ("officer_id",)),
        ("pack", "bag_stock.PackagingRecord", ("officer_id",)),
        ("finished", "bag_stock.FinishedHandover",
         ("sent_by_id", "recipient_id")),
        ("sales", "bag_stock.SalesGoodsHandover",
         ("sent_by_id", "recipient_id")),
        ("warehouse", "finished_store.WarehouseDelivery",
         ("recorded_by_id",)),
        ("bran", "api_v1.BranCollection", ("recorded_by_id",)),
    )
    funnel = []
    for stage_name, label, actor_fields in funnel_specs:
        model = _m(label)
        if model is None:
            continue
        qs = model.objects.all()
        _date_field = ("date" if any(f.name == "date"
                                     for f in model._meta.concrete_fields)
                       else "created_at__date")
        if start:
            qs = qs.filter(**{f"{_date_field}__gte": start})
        if end:
            qs = qs.filter(**{f"{_date_field}__lte": end})
        if scope_own and user is not None:
            from django.db.models import Q
            q = Q()
            for f in actor_fields:
                q |= Q(**{f: user.pk})
            qs = qs.filter(q)
        funnel.append({"stage": stage_name, "count": qs.count()})

    ref = end or timezone.localdate()
    ageing = [{"bucket": b, "amount": Decimal("0"), "count": 0}
              for b in ("0_7_days", "8_30_days", "31_60_days",
                        "over_60_days")]
    for day, _buyer, owed in owed_rows:
        age = max(0, (ref - day).days) if day else 0
        idx = 0 if age <= 7 else 1 if age <= 30 else 2 if age <= 60 else 3
        ageing[idx]["amount"] += owed; ageing[idx]["count"] += 1
    owed_total = sum((o for _d, _b, o in owed_rows), Decimal("0"))
    owed_customers = len({b for _d, b, _o in owed_rows if b})
    top_sellers = [{"name": r["name"], "packs": _s(r["packs"]),
                    "amount": _s(r["amount"])}
                   for r in sorted(
                       sellers.values(),
                       key=lambda r: (r["amount"], r["packs"]),
                       reverse=True)[:10]]
    _weekday_names = ("Monday", "Tuesday", "Wednesday", "Thursday",
                      "Friday", "Saturday", "Sunday")
    sales_by_weekday = []
    for i in range(7):
        row = {"weekday": _weekday_names[i], "weekday_index": i}
        for mat in ("maize", "wheat"):
            packs, amount = by_weekday[i][mat]
            row[mat] = {"packs": _s(packs), "amount": _s(amount)}
            row[f"{mat}_packs"] = _s(packs)
            row[f"{mat}_amount"] = _s(amount)
        row["total"] = {
            "packs": _s(by_weekday[i]["maize"][0]
                        + by_weekday[i]["wheat"][0]),
            "amount": _s(by_weekday[i]["maize"][1]
                         + by_weekday[i]["wheat"][1])}
        row["total_packs"] = row["total"]["packs"]
        row["total_amount"] = row["total"]["amount"]
        sales_by_weekday.append(row)
    _wd_total_amount = sum(
        (by_weekday[i][m][1] for i in range(7) for m in ("maize", "wheat")),
        Decimal("0"))
    _wd_total_packs = sum(
        (by_weekday[i][m][0] for i in range(7) for m in ("maize", "wheat")),
        Decimal("0"))
    # Integration 2026-12-29b: KPI figures on the same basis as the
    # charts (reported + direct + team), so KPI == chart total.
    _sales_total = sum((v[1] for v in by_material.values()), Decimal("0"))
    _sales_packs = sum((v[0] for v in by_material.values()), Decimal("0"))
    def _chan(rows, amt_field, qty_field):
        return {"amount": _s(sum((_dec(getattr(r, amt_field, 0))
                                  for r in rows), Decimal("0"))),
                "packs": _s(sum((_dec(getattr(r, qty_field, 0))
                                 for r in rows), Decimal("0")))}
    _Milling = _m("bag_stock.MillingRecord")
    _Packaging = _m("bag_stock.PackagingRecord")
    _Cleaning = _m("bag_stock.CleaningJob")
    _Delivery = _m("finished_store.WarehouseDelivery")
    _Money = _m("commerce.MoneyHandover")
    _Receipt = _m("commerce.MoneyHandoverReceipt")
    def _period_qs(model, **extra):
        if model is None:
            return model.objects.none() if model else []
        qs = model.objects.filter(**extra)
        _df = ("date" if any(f.name == "date"
                             for f in model._meta.concrete_fields)
               else "created_at__date")
        if start:
            qs = qs.filter(**{f"{_df}__gte": start})
        if end:
            qs = qs.filter(**{f"{_df}__lte": end})
        if scope_own and user is not None:
            for _f in ("recorded_by_id", "officer_id", "issued_by_id"):
                if any(f.name == _f[:-3] for f in model._meta.concrete_fields):
                    qs = qs.filter(**{_f: user.pk}); break
        return qs
    _powder_by_day = []
    if _Milling is not None:
        _pd = defaultdict(Decimal)
        for _r in _period_qs(_Milling):
            if _r.date:
                _pd[_r.date] += _dec(_r.powder_kg)
        _powder_by_day = [{"date": d.isoformat(), "amount": _s(v),
                           "powder_kg": _s(v), "count": _s(v)}
                          for d, v in sorted(_pd.items())]
    _trail = {}
    if _Money is not None:
        for _route, _key in (("sales_to_gm", "to_gm"), ("gm_to_md", "to_md")):
            _rows = list(_period_qs(_Money, route=_route))
            _ids = [r.pk for r in _rows]
            _accepted = (_sum(_Receipt, "amount", handover_id__in=_ids)
                         if _ids else Decimal("0"))
            _waiting = Decimal("0")
            for _r in _rows:
                if _r.status in ("pending", "review"):
                    _rec = _sum(_Receipt, "amount", handover_id=_r.pk)
                    _waiting += max(_dec(_r.amount) - _rec, Decimal("0"))
            _trail[_key] = {"sent": _s(sum((_dec(r.amount) for r in _rows),
                                           Decimal("0"))),
                            "accepted": _s(_accepted),
                            "waiting": _s(_waiting)}
        _follow_paid = Decimal("0")
        for _label, _extra in (
                ("commerce.ReportedCustomerPayment", {}),
                ("sales.DirectSaleFollowUpPayment",
                 {"sale__status__in": DIRECT_SALE_STATUSES})):
            _follow_paid += _sum(_m(_label), "amount",
                                 **_period_flt(start, end), **_extra)
        _trail["customer_paid"] = _s(
            sum((_dec(getattr(s, "amount_paid", 0)) for s in reported),
                Decimal("0"))
            + sum((_dec(s.amount_received_cash)
                   + _dec(s.amount_received_transfer) for s in direct),
                  Decimal("0"))
            + _follow_paid)
        _trail["followup_paid"] = _s(_follow_paid)
        _trail["waiting_total"] = _s(
            _dec(_trail.get("to_gm", {}).get("waiting"))
            + _dec(_trail.get("to_md", {}).get("waiting")))
    _deliv = {}
    if _Delivery is not None:
        _drows = list(_period_qs(_Delivery))
        _deliv = {
            "delivered": sum(1 for r in _drows if r.status in
                             ("accepted", "closed_with_shortage",
                              "delivered", "verified", "completed")),
            "shortage_waiting_md": sum(
                1 for r in _drows
                if r.status == "shortage_waiting_md"),
            "to_verify": sum(1 for r in _drows if r.status == "pending"),
            "partial": sum(1 for r in _drows if r.status == "partial"),
            "rejected": sum(1 for r in _drows if r.status == "rejected"),
            "total": len(_drows),
            "quantity_accepted": _s(sum(
                (_dec(r.received_quantity) for r in _drows), Decimal("0")))}
    _flow = {
        "raw_bought_bags": _s(_sum(_m("procurement.RawMaterialReceipt"),
                                   "num_bags",
                                   **({"date__gte": start} if start else {}),
                                   **({"date__lte": end} if end else {}))),
        "cleaned_bags": _s(sum((_dec(r.clean_bags) for r in
                                (_m("bag_stock.CleaningReturn").objects.filter(
                                    **({"date__gte": start} if start else {}),
                                    **({"date__lte": end} if end else {}))
                                 if _m("bag_stock.CleaningReturn") else [])),
                               Decimal("0"))),
        "milled_bags": _s(sum((_dec(r.bags) for r in _period_qs(_Milling)),
                              Decimal("0"))),
        "powder_kg": _s(sum((_dec(r.powder_kg)
                             for r in _period_qs(_Milling)), Decimal("0"))),
        "packs_made": _s(sum((_dec(r.packs)
                              for r in _period_qs(_Packaging)), Decimal("0"))),
        "sold_packs": _s(_sales_packs), "sold_amount": _s(_sales_total)}
    _owed = owed_to_company(as_of=end) if end else owed_to_company()
    return {
        "sales_total": _s(_sales_total), "sales_packs": _s(_sales_packs),
        "sales_by_channel": {
            # SM channel includes team sales so SM + direct = total
            # sales (2026-12-29c 18); reported/team kept as detail.
            "sales_managers": {
                "packs": _s(_dec(_chan(reported, "total", "packs")["packs"])
                            + _dec(_chan(team, "gross_value",
                                         "qty_sold")["packs"])),
                "amount": _s(_dec(_chan(reported, "total",
                                        "packs")["amount"])
                             + _dec(_chan(team, "gross_value",
                                          "qty_sold")["amount"])),
                "reported": _chan(reported, "total", "packs"),
                "team": _chan(team, "gross_value", "qty_sold")},
            "direct": _chan(direct, "total_sale_value", "qty_sold"),
            "warehouse": {
                "packs": _s(sum((_dec(getattr(w, "sold_packs", None))
                                 or (_dec(w.amount)
                                     / _dec(w.unit_price)
                                     if _dec(getattr(w, "unit_price", None))
                                     else Decimal("0"))
                                 for w in warehouse_rows), Decimal("0"))),
                "amount": _s(sum((_dec(w.amount)
                                  for w in warehouse_rows), Decimal("0")))},
            "team": _chan(team, "gross_value", "qty_sold"),
            "bran": {
                "bags": _s(sum((_dec(b.qty_sacks)
                                for b in bran_rows), Decimal("0"))),
                "packs": "0.00",
                "amount": _s(sum((_dec(b.amount_cash)
                                  + _dec(b.amount_transfer)
                                  for b in bran_rows), Decimal("0"))),
                "unit": "bags"},
            "total": {"packs": _s(_sales_packs),
                      "amount": _s(_sales_total)},
            "basis": SALES_BASIS},
        "powder_by_day": _powder_by_day,
        "production_flags": {
            "cleaning_needs_review": _period_qs(
                _Cleaning, status="needs_review").count()
            if _Cleaning is not None else 0,
            "milling_needs_review": _period_qs(
                _Milling, review_status="needs_review").count()
            if _Milling is not None else 0,
            "packaging_needs_review": 0},
        "deliveries": _deliv, "company_flow": _flow,
        "money_trail": _trail,
        "charts": {
            "sales_by_day": sales_by_day,
            "sales_by_weekday": sales_by_weekday,
            "sales_by_weekday_total": {
                "packs": _s(_wd_total_packs),
                "amount": _s(_wd_total_amount),
                "maize_amount": _s(sum(
                    (by_weekday[i]["maize"][1] for i in range(7)),
                    Decimal("0"))),
                "wheat_amount": _s(sum(
                    (by_weekday[i]["wheat"][1] for i in range(7)),
                    Decimal("0"))),
                "basis": SALES_BASIS + " Grouped by weekday "
                         "(Monday-Sunday); same basis as the Sales card."},
            "share_by_material": share,
            "powder_by_day": _powder_by_day,
            "funnel": funnel,
            "ageing": [{"bucket": a["bucket"],
                        "amount": _s(a["amount"]),
                        "count": a["count"]} for a in ageing],
        },
        "sales_by_weekday": sales_by_weekday,
        "top_sellers": top_sellers,
        "customer_owed_total": _s(owed_total),
        "period_customer_owed": _s(owed_total),
        # Owed to company from the one source, outstanding at the
        # period end (live when the period is open-ended). Other
        # roles fail closed: no company owed figures.
        "owed_to_company": (_owed if role in ("md", "gm") else None),
        "owed_to_company_total": (_owed["owed_to_company_total"]
                                  if role in ("md", "gm")
                                  else _s(owed_total)),
        "owed_total": (_owed["owed_total"]
                       if role in ("md", "gm") else _s(owed_total)),
        "sales_total": _s(_sales_total),
        "sales_packs": _s(_sales_packs),
        "share_by_seller": top_sellers,
        "owed_customers": owed_customers,
        "owed": ({"total": _owed["owed_total"],
                  "owed_to_company_total":
                      _owed["owed_to_company_total"],
                  "components": _owed["components"],
                  "component_rows": _owed["component_rows"],
                  "with_sales_managers": _owed["with_sales_managers"],
                  "with_warehouses": _owed["with_warehouses"],
                  "warehouse_outstanding":
                      _owed["warehouse_outstanding"],
                  "with_general_manager":
                      _owed["with_general_manager"],
                  "gm_not_yet_sent_to_md":
                      _owed["gm_not_yet_sent_to_md"],
                  "gm_to_md_pending": _owed["gm_to_md_pending"],
                  "direct_owing": _owed["direct_owing"],
                  "direct_not_yet_sent_to_md":
                      _owed["direct_not_yet_sent_to_md"],
                  "manager_not_yet_sent_to_md":
                      _owed["manager_not_yet_sent_to_md"],
                  "sm_sold_money_not_sent_to_gm":
                      _owed["sm_sold_money_not_sent_to_gm"],
                  "sm_unsold_packs_value":
                      _owed["sm_unsold_packs_value"],
                  "with_customers": _owed["with_customers"],
                  "customer_total": _s(owed_total),
                  "period_customer_owed": _s(owed_total),
                  "customers": owed_customers,
                  "count": len(owed_rows),
                  "basis": _owed["basis"] + " customer_total is "
                           "the unpaid balance on reported/direct "
                           "sales dated in the selected period, "
                           "shown separately."}
                 if role in ("md", "gm") else
                 {"total": _s(owed_total),
                  "customer_total": _s(owed_total),
                  "period_customer_owed": _s(owed_total),
                  "customers": owed_customers,
                  "count": len(owed_rows)}),
    }


def report_summary(start, end, user, role, params):
    """Cards + grouped, filtered, paginated records for one period.
    Card/section totals cover the full period; record totals cover
    the full filtered set. Only `records`/`groups` are one page."""
    factory = factory_activity(start, end, user=user, role=role)
    all_records = _report_records(start, end, user, role)
    q = str(params.get("q") or params.get("search") or "").strip().lower()
    want_role = str(params.get("role") or params.get("staff_role")
                    or "").strip().lower()
    want_role = _ROLE_ALIASES.get(want_role, want_role)
    want_mat = str(params.get("material") or params.get("material_type")
                   or "").strip().lower()
    want_type = str(params.get("record_type") or params.get("type")
                    or "").strip().lower().replace("-", "_")
    want_cat = str(params.get("category") or "").strip().lower()
    want_status = str(params.get("status") or "").strip().lower()

    def keep(r):
        if want_cat and r["record_type"] not in _CATEGORIES.get(want_cat, ()):
            return False
        if want_type and r["record_type"] != want_type:
            return False
        if want_mat and r["material"] != want_mat:
            return False
        if want_role and (r["actor_role"] or "") != want_role:
            return False
        if want_status and r["status"] != want_status and                 r["status_label"].lower() != want_status:
            return False
        if q:
            hay = " ".join(str(x or "") for x in (
                r["title"], r["reference"], r["record_type"],
                r["type_label"], r["material"], r["status"],
                r["status_label"], r["actor_name"], r["actor_role"],
                r["record_id"],
                " ".join(str(v) for v in r["fields"].values()))).lower()
            if q not in hay:
                return False
        return True

    filtered = [r for r in all_records if keep(r)]
    try:
        page = max(1, int(params.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(params.get("page_size")
                        or params.get("per_page") or 20)
    except (TypeError, ValueError):
        page_size = 20
    page_size = min(100, max(1, page_size))
    total = len(filtered)
    total_pages = max(1, -(-total // page_size))
    page = min(page, total_pages)
    page_records = filtered[(page - 1) * page_size: page * page_size]
    groups = []
    for r in page_records:
        if not groups or groups[-1]["date"] != r["date"]:
            groups.append({"date": r["date"],
                           "label": r["date"] or "No date",
                           "collapsed": True, "count": 0, "records": []})
        groups[-1]["records"].append(r)
        groups[-1]["count"] += 1
    # Full filtered-set totals (not the page), plus full-period cards.
    by_type, by_status, by_material = {}, {}, {}
    for r in filtered:
        by_type[r["record_type"]] = by_type.get(r["record_type"], 0) + 1
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        if r["material"]:
            by_material[r["material"]] = by_material.get(r["material"], 0) + 1
    cards = _summary_cards(factory, role, user, start, end)
    return {
        "summary_cards": cards,
        "cards": {c["key"]: c for c in cards},
        "filters": {"q": q or None, "role": want_role or None,
                    "material": want_mat or None,
                    "record_type": want_type or None,
                    "category": want_cat or None,
                    "status": want_status or None,
                    "roles": sorted({r["actor_role"] for r in all_records
                                     if r["actor_role"]}),
                    "materials": ["maize", "wheat"],
                    "record_types": sorted({r["record_type"]
                                            for r in all_records}),
                    "categories": sorted(_CATEGORIES),
                    "statuses": sorted({r["status"] for r in all_records})},
        "records": page_records,
        "groups": groups,
        "grouped_by_date": groups,
        "pagination": {"page": page, "page_size": page_size,
                       "total_records": total, "total_pages": total_pages,
                       "has_next": page < total_pages,
                       "has_previous": page > 1,
                       "next_page": page + 1 if page < total_pages else None,
                       "previous_page": page - 1 if page > 1 else None},
        "totals": {"records": total, "period_records": len(all_records),
                   "by_type": by_type, "by_status": by_status,
                   "by_material": by_material,
                   "basis": "Totals cover all records in the selected "
                            "period and filters, not only this page."},
        "factory": factory,
        **_report_extras(start, end, user, role),
    }


def factory_activity(start=None, end=None, user=None, role=None):
    """Complete factory activity in a period. MD/GM see everything;
    other roles see only their own rows. Stock/money positions and
    aged/waiting items are current snapshots, included every period."""
    cache = {}
    sections = {spec[0]: _section(spec, start, end, user, role, cache)
                for spec in _SECTION_SPECS
                if not (role == "gm" and spec[0] == "expenses")}
    if role == "production":
        for _k in ("bran_receipts", "bran_collections", "bran_sales"):
            sections.pop(_k, None)
    if role != "md":
        def _strip_cost(node):
            if isinstance(node, dict):
                for _k in ("total_cost", "cost_per_bag", "landed_cost",
                           "landed_cost_per_bag", "cost_status"):
                    node.pop(_k, None)
                for _v in node.values():
                    _strip_cost(_v)
            elif isinstance(node, list):
                for _v in node:
                    _strip_cost(_v)
        _strip_cost(sections)
    aged = aged_handovers(role, user)
    return {
        "sections": list(sections.keys()) + [
            "handovers", "stock_positions", "money_positions",
            "aged_waiting"],
        "activity": sections,
        "stock_positions": stock_balances(role, user),
        "money_positions": {**money_summary(role, user),
                            **({"customer_outstanding":
                                customer_balances(role, user)["total_outstanding"]}
                               if role in ("md", "gm", "sales_manager")
                               else {})},
        "aged_waiting": aged,
    }


def team_ledger(person_id):
    Dist = _m("sales.SalesDistributionRecord"); Result = _m("sales.SalesResult")
    live = {"sales_person_id": person_id, "is_corrected": False}
    net = _sum(Result, "net_due_to_company", **live)
    received = _sum(Result, "amount_returned", **live)
    out = {"sales_person_id": person_id,
            "packs_given": _s(_sum(Dist, "qty_given", sales_person_id=person_id)),
            "packs_sold": _s(_sum(Result, "qty_sold", **live)),
            "packs_returned": _s(_sum(Result, "qty_returned", **live)),
            "gross_value": _s(_sum(Result, "gross_value", **live)),
            "commission_amount": _s(_sum(Result, "commission_amount", **live)),
            "amount_returned": _s(received),
            "amount_received": _s(received),
            "net_due_to_company": _s(net),
            "company_due": _s(net),
            "outstanding_amount": _s(max(Decimal("0"), net - received)),
        "still_owing": _s(max(Decimal("0"), net - received)),
        "balance_owed": _s(max(Decimal("0"), net - received))}
    try:
        from .team_sales import member_goods, num
        goods = member_goods(int(person_id))
        out["goods_in_hand"] = {m: num(goods[m]) for m in goods}
        out["goods_in_hand"]["total"] = num(sum(goods.values()))
        out["packs_held"] = out["goods_in_hand"]["total"]
        out["holds_now"] = out["goods_in_hand"]["total"]
        out["packs_out"] = out["goods_in_hand"]["total"]
        out["wheat_in_hand"] = out["goods_in_hand"]["wheat"]
        out["maize_in_hand"] = out["goods_in_hand"]["maize"]
    except Exception:
        out["goods_in_hand"] = {"wheat": 0, "maize": 0, "total": 0}
    return out


def custodian_figures(user_id, month=None):
    return _memo(("agg", "custodian_figures", (user_id, month)),
                 lambda: _custodian_figures_impl(user_id, month))


def _custodian_figures_impl(user_id, month=None):
    today = timezone.localdate()
    # Records made / today / last activity across the person's models.
    specs = [
        ("procurement.RawMaterialReceipt", "received_by_id"),
        ("bag_stock.CleaningJob", "issued_by_id"),
        ("bag_stock.ProductionTransfer", "sent_by_id"),
        ("bag_stock.MillingRecord", "officer_id"),
        ("bag_stock.PackagingRecord", "officer_id"),
        ("bag_stock.FinishedHandover", "sent_by_id"),
        ("bag_stock.SalesGoodsHandover", "sent_by_id"),
        ("commerce.ReportedSale", "recorded_by_id"),
        ("sales.DirectSalePayment", "recorded_by_id"),
        ("commerce.MoneyHandover", "sender_id"),
        ("pricing.OperationalExpense", "recorded_by_id"),
    ]
    records_made = 0; records_today = 0; last = None
    # One aggregate query per model (was count + today + latest = 3),
    # memoised per request across custodians (2026-12-29d 7).
    from django.db.models import Count as _Count, Max as _Max, Q as _Q
    for label, field in specs:
        model = _m(label)
        if model is None:
            continue
        try:
            _fields = {f.name for f in model._meta.concrete_fields}
            _df = "date" if "date" in _fields else "created_at__date"
            _agg = {"made": _Count("pk"),
                    "today": _Count("pk", filter=_Q(**{_df: today}))}
            if "created_at" in _fields:
                _agg["last"] = _Max("created_at")
            row = _memo(
                ("custodian_counts", label, user_id),
                lambda model=model, field=field, _agg=_agg:
                model.objects.filter(**{field: user_id})
                .aggregate(**_agg))
            records_made += row.get("made") or 0
            records_today += row.get("today") or 0
            if row.get("last") and (last is None or row["last"] > last):
                last = row["last"]
        except Exception:
            continue
    team_packs = None
    try:
        from .team_sales import team_goods_for_sm
        _tg = team_goods_for_sm(int(user_id))
        team_packs = _s(sum(_tg.values(), Decimal("0")))
    except Exception:
        team_packs = None
    # Pending packs addressed to this person (goods only, not bags).
    packs_pending = 0
    for label, sent_f, recv_f in (
            ("bag_stock.FinishedHandover", "packs", "received_packs"),
            ("bag_stock.SalesGoodsHandover", "packs", "received_packs")):
        model = _m(label)
        if model is not None:
            for o in model.objects.filter(
                    recipient_id=user_id,
                    status__in=("pending", "partial", "disputed")):
                packs_pending += max(
                    int(getattr(o, sent_f) or 0)
                    - int(getattr(o, recv_f) or 0)
                    - int(getattr(o, "shortage_qty", 0) or 0), 0)
    money_pending = Decimal("0")
    Money = _m("commerce.MoneyHandover")
    Receipt = _m("commerce.MoneyHandoverReceipt")
    if Money is not None:
        for o in Money.objects.filter(
                recipient_id=user_id,
                status__in=("pending", "review")):
            _rec = _sum(Receipt, "amount", handover_id=o.pk)
            money_pending += max(_dec(o.amount) - _rec, Decimal("0"))
    # Real holdings by role (Sarah 2026-12-29c 22): name/initials/
    # role plus bags/flour/packs/money, maize/wheat, Available and
    # Pending, from the same custody balances the person sees.
    _person = {}
    _holdings = {}
    _balances = []
    _totals = {}
    _role = None
    try:
        from . import auth as _auth
        _u = _auth.user_model().objects.filter(pk=user_id).first()
        if _u is not None:
            _role = _auth.role_of(_u)
            from .serializers import initials_of
            from .role_management import ROLE_TITLES
            _name = _u.full_name or _u.username or ""
            _person = {
                "id": _u.pk, "user_id": _u.pk, "name": _name,
                "full_name": _name, "staff_name": _name,
                "initials": initials_of(_name),
                "username": _u.username,
                "role": _role,
                "role_title": ROLE_TITLES.get(_role, _role),
                "role_label": ROLE_TITLES.get(_role, _role),
                "is_active": _u.is_active,
                "status": "active" if _u.is_active else "inactive",
            }
            from .custody import custody_payload
            _payload = custody_payload(_u, month=month)
            _balances = _payload.get("balances") or []
            _totals = _payload.get("totals") or {}
            def _unit_holdings(unit, keys=None, location=False):
                # Personal holdings only: factory location rows and
                # duplicate alias rows (GM goods = packs_in_hand)
                # never double-count a person's holding. Bran bags
                # are their own holding, never inside bags (else
                # bags + bran_bags double-counts bran).
                rows = [b for b in _balances if b.get("unit") == unit
                        and ((b.get("scope") == "location")
                             if location else
                             (b.get("scope") != "location"))
                        and (keys is None or b.get("key") in keys)
                        and not (unit == "bags" and keys is None
                                 and b.get("key") == "bran_bags")]
                if any(b.get("key", "").startswith("goods_")
                       for b in rows):
                    rows = [b for b in rows
                            if b.get("key") != "packs_in_hand"]
                def _sum(field, mat=None):
                    return sum((_dec(b.get(field)) for b in rows
                                if mat is None
                                or b.get("material") == mat),
                               Decimal("0"))
                return {
                    "maize": _s(_sum("total", "maize")),
                    "wheat": _s(_sum("total", "wheat")),
                    "total": _s(_sum("total")),
                    "available": _s(_sum("available")),
                    "pending": _s(_sum("pending")),
                    "available_maize": _s(_sum("available", "maize")),
                    "available_wheat": _s(_sum("available", "wheat")),
                    "pending_maize": _s(_sum("pending", "maize")),
                    "pending_wheat": _s(_sum("pending", "wheat")),
                    "unit": unit,
                }
            _money_total = _dec(_totals.get("money_total"))
            if _role == "md":
                _money_total = _dec(
                    _totals.get("cash_received_by_md")
                    or _totals.get("money_total"))
            _location_packs = _unit_holdings(
                "packs",
                {"production_packs", "finished_store_packs",
                 "sales_packs", "gm_packs", "team_packs",
                 "warehouse_packs"},
                location=True)
            _location_packs["basis"] = (
                "Factory location packs: production + finished "
                "store + Sales Managers + GM + team + warehouse "
                "net still held. packs_in_hand alias excluded "
                "so Sales Manager/team packs count once.")
            _personal_packs = _unit_holdings("packs")
            _holdings = {
                "bags": _unit_holdings("bags"),
                "bran_bags": _unit_holdings("bags", {"bran_bags"}),
                "flour_kg": _unit_holdings("kg"),
                # MD holds no packs personally; his custodian
                # packs are the factory location packs, labelled.
                "packs": (_location_packs if _role == "md"
                          else _personal_packs),
                "personal_packs": _personal_packs,
                "location_packs": _location_packs,
                "money": {
                    "total": _s(_money_total),
                    "available": _s(_dec(
                        _totals.get("money_available")
                        or _money_total)),
                    "pending": _s(_dec(_totals.get("money_pending"))
                                  or money_pending),
                    "unit": "NGN"},
                "team_packs": team_packs,
            }
    except Exception:
        _person = _person or {}
        _holdings = _holdings or {}
    _packs_total = (_holdings.get("packs") or {}).get("total")
    _bags_total = (_holdings.get("bags") or {}).get("total")
    _flour_total = (_holdings.get("flour_kg") or {}).get("total")
    _money_total_s = (_holdings.get("money") or {}).get("total")
    return {
        **_person,
        "user_id": user_id,
        "role": _role,
        "holdings": _holdings,
        "balances": _balances,
        "totals": _totals,
        "packs": _packs_total, "packs_in_hand": _packs_total,
        "bags": _bags_total, "flour_kg": _flour_total,
        "money": _money_total_s,
        "production_waiting": _count(_m("bag_stock.ProductionTransfer"), recipient_id=user_id, status="pending"),
        "finished_waiting": _count(_m("bag_stock.FinishedHandover"), recipient_id=user_id, status__in=("pending", "partial", "disputed")),
        "sales_waiting": _count(_m("bag_stock.SalesGoodsHandover"), recipient_id=user_id, status__in=("pending", "disputed")),
        "money_waiting": _count(_m("commerce.MoneyHandover"), recipient_id=user_id, status="pending"),
        "money_sent_waiting": _count(_m("commerce.MoneyHandover"), sender_id=user_id, status="pending"),
        "team_packs": team_packs, "team_holds": team_packs,
        "packs_pending": packs_pending,
        "money_pending": _s(money_pending),
        "last_activity": last.isoformat() if last else None,
        "records_today": records_today,
        "records_made": records_made,
    }


def ledger_movements(user=None, role=None, limit=100):
    """Real movement rows for screen 19: raw receipts, cleaning jobs
    and production handovers merged, newest first."""
    rows = []
    def _name(uid):
        u = _m("accounts.User")
        uu = u.objects.filter(pk=uid).first() if u and uid else None
        return ((getattr(uu, "full_name", "") or uu.username) if uu else "")
    Raw = _m("procurement.RawMaterialReceipt")
    if Raw is not None:
        for o in Raw.objects.order_by("-id")[:limit]:
            rows.append({"id": o.pk, "record_id": o.pk,
                         "resource": "raw-receipts", "record_type": "raw-receipts",
                         "kind": "receipt", "label": "Raw receipt",
                         "material": o.material_type, "quantity": o.num_bags,
                         "unit": "bags", "status": o.cost_status or "recorded",
                         "reference": getattr(o, "reference_no", None)
                         or f"RAW-{o.pk}",
                         "person_name": _name(o.received_by_id),
                         "supplier": o.supplier,
                         "date": o.date.isoformat() if o.date else None,
                         "created_at": o.created_at.isoformat()
                         if o.created_at else None})
    Job = _m("bag_stock.CleaningJob")
    if Job is not None:
        for o in Job.objects.order_by("-id")[:limit]:
            rows.append({"id": o.pk, "record_id": o.pk,
                         "resource": "cleaning-jobs", "record_type": "cleaning-jobs",
                         "kind": "cleaning", "label": "Cleaning job",
                         "material": o.material, "quantity": o.issued_bags,
                         "unit": "bags", "status": o.status,
                         "reference": f"CLN-{o.pk}",
                         "person_name": o.cleaner,
                         "date": o.date.isoformat() if o.date else None,
                         "created_at": o.created_at.isoformat()
                         if o.created_at else None})
    Transfer = _m("bag_stock.ProductionTransfer")
    if Transfer is not None:
        for o in Transfer.objects.order_by("-id")[:limit]:
            rows.append({"id": o.pk, "record_id": o.pk,
                         "resource": "production-handovers",
                         "record_type": "production-handovers",
                         "kind": "production", "label": "To production",
                         "material": o.material, "quantity": o.bags,
                         "unit": "bags", "status": o.status,
                         "reference": f"PRO-{o.pk}",
                         "person_name": _name(o.recipient_id),
                         "sender_name": _name(o.sent_by_id),
                         "receiver_name": _name(o.recipient_id),
                         "date": o.date.isoformat() if o.date else None,
                         "created_at": o.created_at.isoformat()
                         if o.created_at else None})
    rows.sort(key=lambda r: r["created_at"] or r["date"] or "",
              reverse=True)
    return rows[:limit]


def decisions_queue(role=None, user=None):
    """MD decision queue counts + rows per source (screen 84)."""
    from .models import ApiRecord
    out = {"corrections_pending": _count(
               _m("api_v1.RecordCorrection"), status="pending"),
           # Expenses are complete on record: never waiting.
           "expenses_pending": 0,
           "stock_adjustments_pending": ApiRecord.objects.filter(
               kind="stock-adjustments",
               status__in=("recorded", "pending", "needs_review")).count(),
           "raw_receipts_to_price": _count(
               _m("procurement.RawMaterialReceipt"),
               cost_status__in=("pending", "waiting", "")) if _m(
               "procurement.RawMaterialReceipt") else 0,
           "disputed_handovers": _count(
               _m("bag_stock.FinishedHandover"),
               status__in=("disputed", "partial")),
           "target_rewards_pending": _count(
               _m("pricing.SalesTarget"), reward_status="pending",
               target_hit_at__isnull=False)}
    out["total_waiting"] = sum(out.values())
    out.update(oversight_counts(role, user))
    out["total_waiting"] = sum(
        out[k] for k in ("corrections_pending", "expenses_pending",
                         "stock_adjustments_pending",
                         "raw_receipts_to_price", "disputed_handovers",
                         "target_rewards_pending"))
    # Rows the MD can act on (2026-12-30d): each unpriced
    # procurement, with the endpoint that sets its price per bag.
    _Raw = _m("procurement.RawMaterialReceipt")
    _rows = []
    if _Raw is not None:
        for o in _Raw.objects.select_related("received_by").filter(
                cost_status__in=("pending", "waiting", "")
                ).order_by("date", "id")[:200]:
            _rows.append({
                "id": o.pk, "record_id": o.pk,
                "resource": "raw-receipts",
                "kind": "procurement_price",
                "label": "Set price per bag",
                "title": f"{(o.material_type or '').title()} "
                         f"procurement - {o.num_bags} bags",
                "material": o.material_type, "bags": o.num_bags,
                "quantity": o.num_bags, "unit": "bags",
                "supplier": o.supplier,
                "received_by_id": o.received_by_id,
                "received_by_name": (getattr(o.received_by, "full_name", "") or ""),
                "date": o.date.isoformat() if o.date else None,
                "status": "pending",
                "status_label": "Waiting for MD to set price",
                "reference": getattr(o, "reference_no", "") or f"RAW-{o.pk}",
                "action": "set_price",
                "action_path": f"/api/v1/raw-receipts/{o.pk}/cost/",
                "fields": ["cost_per_bag"],
            })
    out["procurement_to_price"] = _rows
    out["items"] = _rows
    out["rows"] = _rows
    return out


def money_trace(sale_id):
    Reported = _m("commerce.ReportedSale"); CustPay = _m("commerce.ReportedCustomerPayment")
    Alloc = _m("commerce.ReportedPaymentAllocation")
    sale = Reported.objects.filter(pk=sale_id).first() if Reported and str(sale_id).isdigit() else None
    if sale is None:
        return {"sale_id": sale_id, "found": False}
    payments = list(CustPay.objects.filter(sale_id=sale.pk).values("id", "date", "method", "amount")) if CustPay else []
    paid = sum((Decimal(str(p["amount"] or 0)) for p in payments), Decimal("0"))
    allocs = []
    if Alloc is not None and payments:
        allocs = list(Alloc.objects.filter(payment_id__in=[p["id"] for p in payments])
                      .values("id", "payment_id", "handover_id", "amount"))
    for p in payments:
        p["date"] = p["date"].isoformat() if p["date"] else None
        p["amount"] = _s(p["amount"])
    for a in allocs:
        a["amount"] = _s(a["amount"])
    return {"sale_id": sale.pk, "found": True, "buyer": sale.buyer,
            "total": _s(sale.total), "paid": _s(paid),
            "outstanding": _s(Decimal(str(sale.total or 0)) - paid),
            "payments": payments, "allocations": allocs}


# ------------------------------------------------- handover workflow ----
# Owner 2026-12-26: send = pending queue only; goods/money remain with
# the sender until the receiver accepts; reject/return needs a reason
# and stays with the sender. Every handover appears in the MD daily
# report (sent, accepted or rejected that day).

def _person(user_id, cache, when=None):
    key = (user_id, when.isoformat() if hasattr(when, "isoformat") else when)
    if key not in cache:
        User = apps.get_model("accounts.User")
        u = User.objects.filter(pk=user_id).first() if user_id else None
        role = None
        try:
            from .role_management import role_at_time, ROLE_TITLES
            role = role_at_time(user_id, when)
        except Exception:
            ROLE_TITLES = {}
        cache[key] = ({"id": u.pk,
                       "full_name": getattr(u, "full_name", "") or "",
                       "username": getattr(u, "username", "") or "",
                       "role": role,
                       "role_title": ROLE_TITLES.get(role)}
                      if u else {"id": user_id, "full_name": "",
                                 "username": "", "role": role,
                                 "role_title": ROLE_TITLES.get(role)})
    return cache[key]


def _handover_row(kind, obj, cache, sender_id, receiver_id, material,
                  quantity, unit, reason=""):
    return {
        "type": kind, "id": obj.pk,
        "resource": kind,
        "sender": _person(sender_id, cache, getattr(obj, "created_at", None)),
        "receiver": _person(receiver_id, cache, getattr(obj, "created_at", None)),
        "material": material,
        "quantity": _s(quantity) if unit == "naira" else num_qty(quantity),
        "unit": unit,
        "unit_label": "₦" if unit == "naira" else unit,
        "material_label": (material or "").title() if material else None,
        "status": getattr(obj, "status", ""),
        "date": obj.date.isoformat() if getattr(obj, "date", None) else None,
        "created_at": obj.created_at.isoformat()
        if getattr(obj, "created_at", None) else None,
        "decided_at": obj.decided_at.isoformat()
        if getattr(obj, "decided_at", None) else None,
        "reason": reason or getattr(obj, "reason", "") or
        getattr(obj, "rejection_reason", "") or "",
        "receipt_number": f"{kind[:3].upper()}-{obj.pk}",
        "sender_name": _person(sender_id, cache,
                               getattr(obj, "created_at", None)
                               ).get("full_name", ""),
        "receiver_name": _person(receiver_id, cache,
                                 getattr(obj, "created_at", None)
                                 ).get("full_name", ""),
        "sent_quantity": _s(getattr(obj, "amount", quantity))
        if unit == "naira" else num_qty(
            getattr(obj, "bags", None) or getattr(obj, "packs", None)
            or getattr(obj, "quantity", None) or quantity),
        "quantity_label": (f"₦{quantity}" if unit == "naira"
                           else f"{quantity} {unit}" if unit else None),
        "shortage_qty": getattr(obj, "shortage_qty", 0) or 0,
        # Genuine shortage only: quantity actually ticked > 0.
        "shortage_confirmed": bool(
            (getattr(obj, "shortage_qty", 0) or 0) > 0
            and getattr(obj, "status", "") in (
                "closed_with_shortage", "shortage_waiting_md")),
        "shortage_quantity": getattr(obj, "shortage_qty", 0) or 0,
        "missing_quantity": getattr(obj, "shortage_qty", 0) or 0,
        "version": getattr(obj, "version", 1) or 1,
        # Reject/return dispute (Sarah 2026-12-30).
        "dispute_stage": getattr(obj, "dispute_stage", "") or "",
        "dispute_qty": (str(obj.dispute_qty)
                        if getattr(obj, "dispute_qty", None) is not None
                        else None),
        "dispute_settle_outcome": getattr(
            obj, "dispute_settle_outcome", "") or "",
        "dispute_settle_note": getattr(
            obj, "dispute_settle_note", "") or "",
        "dispute_against_note": getattr(
            obj, "dispute_against_note", "") or "",
        "dispute_referral_note": getattr(
            obj, "dispute_referral_note", "") or "",
    }


def num_qty(v):
    try:
        d = Decimal(str(v or 0))
    except Exception:
        return 0
    return int(d) if d == d.to_integral_value() else float(d)


def _money_confirmed_map():
    """{handover_id: confirmed Decimal} in ONE grouped query
    (was one query per money handover)."""
    def build():
        Receipt = _m("commerce.MoneyHandoverReceipt")
        if Receipt is None:
            return {}
        return {row["handover_id"]: _dec(row["t"]) for row in
                Receipt.objects.values("handover_id")
                .annotate(t=Sum("amount"))}
    return _memo(("money_confirmed_map",), build)


def _all_handover_rows(statuses=None, limit=1000):
    """Handover rows, optionally DB-filtered by status so pending /
    history views never load every record ever made. Memoised per
    request (incoming/needs-action/who-holds share one build)."""
    key = ("all_handover_rows",
           tuple(statuses) if statuses else None, limit)
    return _memo(key, lambda: _all_handover_rows_impl(statuses, limit))


def _all_handover_rows_impl(statuses=None, limit=1000):
    cache = {}
    rows = []

    def qs(model):
        q = model.objects.all()
        if statuses:
            q = q.filter(status__in=statuses)
        return q.order_by("-pk")[:limit]

    Transfer = _m("bag_stock.ProductionTransfer")
    for o in qs(Transfer):
        row = _handover_row(
            "production-handovers", o, cache, o.sent_by_id, o.recipient_id,
            o.material, o.bags - (o.received_bags or 0) - (o.shortage_qty or 0), "bags")
        row["sent_quantity"] = o.bags
        row["received_quantity"] = o.received_bags or 0
        row["remaining_quantity"] = row["quantity"]
        rows.append(row)
    Finished = _m("bag_stock.FinishedHandover")
    for o in qs(Finished):
        row = _handover_row(
            "finished-handovers", o, cache, o.sent_by_id, o.recipient_id,
            o.material, o.packs - (o.received_packs or 0) - (o.returned_packs or 0) - (o.shortage_qty or 0), "packs")
        row["received_packs"] = o.received_packs
        row["sent_quantity"] = o.packs
        row["received_quantity"] = o.received_packs or 0
        row["returned_quantity"] = o.returned_packs or 0
        row["remaining_quantity"] = row["quantity"]
        row["pack_size_kg"] = num_qty(o.pack_size_kg)
        rows.append(row)
    Sales = _m("bag_stock.SalesGoodsHandover")
    for o in qs(Sales):
        row = _handover_row(
            "sales-handovers", o, cache, o.sent_by_id, o.recipient_id,
            o.material, o.packs - (o.received_packs or 0) - (o.shortage_qty or 0), "packs")
        row["received_packs"] = o.received_packs
        row["sent_quantity"] = o.packs
        row["received_quantity"] = o.received_packs or 0
        row["remaining_quantity"] = row["quantity"]
        row["pack_size_kg"] = num_qty(o.pack_size_kg)
        rows.append(row)
    Money = _m("commerce.MoneyHandover")
    _confirmed_map = _money_confirmed_map()
    for o in qs(Money):
        _confirmed = _confirmed_map.get(o.pk, Decimal("0"))
        row = _handover_row(
            "money-handovers", o, cache, o.sender_id, o.recipient_id,
            None, _dec(o.amount) - _confirmed, "naira")
        row["sent_amount"] = _s(o.amount)
        row["confirmed_amount"] = _s(_confirmed)
        row["remaining_amount"] = _s(_dec(o.amount) - _confirmed)
        row["sent_quantity"] = _s(o.amount)
        row["received_quantity"] = _s(_confirmed)
        row["remaining_quantity"] = row["remaining_amount"]
        if 0 < _confirmed < _dec(o.amount) and o.status in (
                "pending", "review"):
            row["display_status"] = "partial"
        row["route"] = o.route
        row["method"] = o.method
        row["attachment_id"] = getattr(o, "attachment_id", "") or None
        rows.append(row)
    Bran = _m("api_v1.BranCollection")
    for o in qs(Bran):
        row = _handover_row(
            "bran-collections", o, cache, o.recorded_by_id,
            o.confirmed_by_id, o.material, o.bags - (o.confirmed_bags or 0) - (o.shortage_qty or 0), "bags")
        row["date"] = o.created_at.date().isoformat() if o.created_at else None
        row["decided_at"] = (o.confirmed_at.isoformat()
                             if o.confirmed_at else None)
        row["customer_name"] = o.customer_name
        row["sent_quantity"] = o.bags
        row["received_quantity"] = o.confirmed_bags or 0
        row["remaining_quantity"] = row["quantity"]
        rows.append(row)
    Delivery = _m("finished_store.WarehouseDelivery")
    for o in qs(Delivery):
        row = _handover_row(
            "warehouse-deliveries", o, cache, o.recorded_by_id, None,
            o.material_type, o.quantity - (o.received_quantity or 0) - (o.shortage_qty or 0), "packs",
            reason=getattr(o, "confirm_note", "") or "")
        row["decided_at"] = (o.confirmed_at.isoformat()
                             if o.confirmed_at else None)
        row["receiver"] = {"id": None, "full_name": o.supply_to,
                           "username": ""}
        row["warehouse_name"] = o.display_warehouse_name
        row["delivery_name"] = o.delivery_name
        row["state"] = getattr(o, "state", "") or ""
        row["driver_name"] = getattr(o, "driver_name", "") or ""
        row["driver_phone"] = getattr(o, "driver_phone", "") or ""
        row["receiver_name"] = o.supply_to
        row["receiver_phone"] = o.supply_to_phone
        row["sent_quantity"] = o.quantity
        row["received_quantity"] = o.received_quantity or 0
        row["remaining_quantity"] = row["quantity"]
        rows.append(row)
    return rows


_PENDING_STATUSES = ("pending", "partial", "disputed", "review",
                     "pending_gm")
# 2026-12-29d item 4: "Nothing open" showed while handovers were
# still open because returned/rejected (waiting for the sender to
# confirm the return), pending_md and shortage_waiting_md were not
# counted as open. Open = anyone still has to act or confirm.
_OPEN_STATUSES = _PENDING_STATUSES + (
    "pending_md", "shortage_waiting_md", "returned", "rejected")
_HISTORY_STATUSES = (
    "accepted", "received", "confirmed", "resolved",
    "returned_confirmed", "closed", "closed_with_shortage",
    "completed", "approved")


def _handover_viewer(r, user, role=None):
    """Sender Pending; the person/role who must act Waiting."""
    from .serializers import plain_label
    uid = getattr(user, "pk", user)
    direction = ("outgoing" if uid and uid == r["sender"].get("id")
                 else "incoming" if uid and uid == r["receiver"].get("id")
                 else "oversight")
    st = r["status"]
    actor_role = {("warehouse-deliveries", "pending"): "gm",
                  ("bran-collections", "pending_gm"): "gm"}.get(
                      (r["type"], st))
    if actor_role:
        waiting = role == actor_role and direction != "outgoing"
        r["viewer_status"] = "waiting" if waiting else "pending"
        r["status_label"] = ("Waiting for your decision" if waiting
                             else "Pending")
        if waiting:
            direction = "incoming"
    elif st in ("pending", "pending_md", "pending_gm"):
        waiting = direction == "incoming" or (
            st == "pending_md" and role == "md") or (
            st == "pending_gm" and role == "gm")
        r["viewer_status"] = "waiting" if waiting else "pending"
        r["status_label"] = ("Waiting for MD" if waiting and st == "pending_md"
                             else "Waiting for your decision" if waiting
                             else "Pending")
        if waiting and direction == "oversight":
            direction = "incoming"
    elif r.get("dispute_stage") in (
            "rejected_waiting_sender", "against_waiting_md",
            "with_gm_reconcile"):
        from .handover_ops import STAGE_LABELS as _SL
        _actor = {"rejected_waiting_sender": direction == "outgoing",
                  "against_waiting_md": role == "md",
                  "with_gm_reconcile": role == "gm"}[r["dispute_stage"]]
        r["viewer_status"] = "waiting" if _actor else "pending"
        r["status_label"] = _SL[r["dispute_stage"]]
        r["needs_action"] = bool(_actor)
        if _actor:
            direction = "incoming"
    elif st in ("returned", "rejected") and direction == "outgoing":
        r["viewer_status"] = "confirm_return"
        r["status_label"] = "Confirm return"
    elif st == "partial":
        _actor = direction == "incoming" or (
            r["type"] in ("warehouse-deliveries", "bran-collections")
            and role == "gm" and direction != "outgoing")
        r["viewer_status"] = "waiting" if _actor else "partial"
        r["status_label"] = ("Waiting for your decision" if _actor
                             else "Part received")
        r["part_received"] = True
        if _actor:
            direction = "incoming"
    elif st == "shortage_waiting_md" and not (
            (r.get("shortage_qty") or 0) > 0):
        # No shortage ticked: normal handover waiting for receiver.
        r["status"] = "pending"
        r["viewer_status"] = ("waiting" if direction == "incoming"
                              else "pending")
        r["status_label"] = ("Waiting for your decision"
                             if direction == "incoming" else "Pending")
    elif st == "shortage_waiting_md":
        r["viewer_status"] = "waiting" if role == "md" else "pending"
        r["status_label"] = "Shortage: waiting for MD"
    else:
        r["viewer_status"] = st
        r["status_label"] = plain_label(st)
    r["direction"] = direction
    return r


def incoming_handovers(user):
    return _memo(("agg", "incoming_handovers", (getattr(user,'pk',None),)),
                 lambda: _incoming_handovers_impl(user))


def _incoming_handovers_impl(user):
    """Pending handovers addressed to this staff member, all types."""
    rows = [r for r in _all_handover_rows()
            if r["receiver"].get("id") == user.pk
            and r["status"] in _PENDING_STATUSES
            and not r.get("dispute_stage")
            and not (r["type"] == "money-handovers"
                     and _dec(r.get("confirmed_amount")) > 0)]
    # Bran collections and warehouse deliveries wait for the GM
    # (no named staff receiver until he decides).
    _role = None
    try:
        from api_v1 import auth as _A
        _role = _A.role_of(user)
        if _role == "gm":
            _seen = {(r["type"], r["id"]) for r in rows}
            rows += [r for r in _all_handover_rows()
                     if ((r["type"] == "bran-collections"
                          and r["status"] == "pending_gm")
                         or (r["type"] == "warehouse-deliveries"
                             and r["status"] == "pending"))
                     and (r["type"], r["id"]) not in _seen]
    except Exception:
        pass
    for r in rows:
        _handover_viewer(r, user, _role)
        if r["status"] in ("pending", "pending_gm", "partial", "disputed",
                           "review"):
            r["direction"] = "incoming"
    # Sender Confirm return / Against the return (only the sender).
    _seen2 = {(r["type"], r["id"]) for r in rows}
    for r in _all_handover_rows():
        if r["sender"].get("id") == user.pk and (
                r["status"] in ("returned", "rejected")
                or r.get("dispute_stage") == "rejected_waiting_sender") \
                and (r["type"], r["id"]) not in _seen2:
            _handover_viewer(r, user, _role)
            r["direction"] = "outgoing"
            rows.append(r)
    for r in rows:
        r["needs_action"] = True
        _sender_acts = r["status"] in ("returned", "rejected") or \
            r.get("dispute_stage") == "rejected_waiting_sender"
        r["next_actor_id"] = (r["sender"].get("id") if _sender_acts
                              else r["receiver"].get("id"))
        r["next_actor_name"] = (r["sender_name"] if _sender_acts
                                else r["receiver_name"])
        if r.get("dispute_stage") == "rejected_waiting_sender":
            r["action_label"] = "Confirm return"
    rows.sort(key=lambda r: r["created_at"] or "", reverse=True)
    return {"incoming": rows, "needs_action": rows, "count": len(rows)}


def period_handovers(start=None, end=None, user=None, role=None):
    """Every handover sent, accepted or rejected in [start, end]
    (None = all time) for the existing report summary periods
    (daily/weekly/monthly/all). MD and GM see all rows; other roles
    see only rows they are a party to."""
    def _local_day(iso):
        # created_at/decided_at are UTC ISO strings; report periods
        # are local (WAT) days. Slicing the UTC date drops handovers
        # made after midnight local (23:xx UTC) from "today".
        if not iso:
            return ""
        try:
            from datetime import datetime as _dt
            return timezone.localtime(
                _dt.fromisoformat(str(iso).replace("Z", "+00:00"))
            ).date().isoformat()
        except Exception:
            return str(iso)[:10]
    rows = []
    for r in _all_handover_rows():
        sent = _local_day(r["created_at"]) or r["date"] or ""
        decided = _local_day(r["decided_at"])
        def _in(d):
            return bool(d) and (start is None or d >= start.isoformat()) \
                and (end is None or d <= end.isoformat())
        if not (_in(sent) or _in(decided)):
            continue
        if role not in ("md", "gm") and user is not None and \
                user.pk not in (r["sender"].get("id"),
                                r["receiver"].get("id")):
            continue
        r = dict(r)
        if user is not None:
            _handover_viewer(r, user, role)
        r["sent_in_period"] = bool(_in(sent))
        r["decided_in_period"] = bool(_in(decided))
        # Back-compat keys from the daily report.
        r["sent_today"] = r["sent_in_period"]
        r["decided_today"] = r["decided_in_period"]
        rows.append(r)
    rows.sort(key=lambda r: r["created_at"] or "", reverse=True)
    by_status = {}
    by_type = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        by_type[r["type"]] = by_type.get(r["type"], 0) + 1
    return {"handovers": rows, "handover_count": len(rows),
            "handovers_by_status": by_status,
            "handovers_by_type": by_type}


def daily_handovers(on, user=None, role=None):
    return period_handovers(on, on, user=user, role=role)


# ------------------------------------------------- 2026-12-29c ----
def _enrich_row(r, action_label=None, actor=False):
    from .serializers import receipt_number_for, RESOURCE_LABELS
    r = dict(r)
    resource = r.get("resource") or r.get("type")
    r["resource"] = resource
    r["record_id"] = r.get("id")
    r["receipt_number"] = receipt_number_for(resource, r.get("id"))
    r["staff_name"] = r.get("sender_name") or r.get("staff_name") or ""
    r["amount"] = r.get("quantity") if r.get("unit") == "naira" else None
    r["target_resource"] = resource
    r["target_record_id"] = r.get("id")
    r["target_route"] = f"/api/v1/{resource}/{r.get('id')}/"
    r["record_label"] = (
        f"{RESOURCE_LABELS.get(resource, 'Record')} "
        f"{r['receipt_number']}")
    _genuine_shortage = (r.get("status") == "shortage_waiting_md"
                         and (r.get("shortage_qty") or 0) > 0)
    if r.get("status") == "shortage_waiting_md" \
            and not _genuine_shortage:
        r["status"] = "pending"
        r["shortage_confirmed"] = False
    if action_label:
        r["action_label"] = action_label
    elif not r.get("action_label"):
        r["action_label"] = (
            "Review" if _genuine_shortage
            else "Confirm return" if r.get("status") in (
                "returned", "rejected")
            or r.get("dispute_stage") == "rejected_waiting_sender"
            else "Send to GM to reconcile"
            if r.get("dispute_stage") == "against_waiting_md"
            else "Settle" if r.get("dispute_stage") == "with_gm_reconcile"
            else "Confirm" if resource == "money-handovers"
            else "Accept")
    if r.get("dispute_stage"):
        from .handover_ops import STAGE_LABELS as _SL2
        if r["dispute_stage"] in _SL2:
            r["status_label"] = _SL2[r["dispute_stage"]]
    if _genuine_shortage:
        r["status_label"] = "Shortage: waiting for MD"
        r["viewer_status"] = "waiting"
        r["md_actions"] = [
            {"decision": "close", "label": "OK, close"},
            {"decision": "return",
             "label": "Send back for correction"}]
    elif r.get("status") in ("pending", "partial", "pending_gm") \
            and not r.get("dispute_stage") \
            and (actor or r.get("direction") == "incoming"):
        # Needs-action row = waiting receiver: explicit actions.
        # (Who-holds oversight rows keep their neutral label.)
        r["viewer_status"] = "waiting"
        r["status_label"] = "Waiting for your decision"
        _verb = ("confirm" if resource in ("money-handovers",
                                           "bran-collections")
                 else "verify" if resource == "warehouse-deliveries"
                 else "accept")
        r["actions"] = [
            {"action": "accept",
             "label": "Confirm" if _verb == "confirm" else "Accept",
             "endpoint": f"/api/v1/{resource}/{r.get('id')}/{_verb}/"},
            {"action": "part_accept",
             "label": ("Part confirm" if _verb == "confirm"
                       else "Part accept"),
             "endpoint": f"/api/v1/{resource}/{r.get('id')}/{_verb}/"},
            {"action": "reject", "label": "Reject",
             "endpoint": f"/api/v1/{resource}/{r.get('id')}/reject/"}]
        r["available_actions"] = ["accept", "part_accept", "reject"]
        r["can_accept"] = r["can_part_accept"] = r["can_reject"] = True
    if r.get("quantity") is not None and r.get("unit"):
        r["quantity_label"] = (f"₦{r['quantity']}"
                               if r["unit"] == "naira"
                               else f"{r['quantity']} {r['unit']}")
    return r


def _money_confirmed_amount(handover_id):
    Receipt = _m("commerce.MoneyHandoverReceipt")
    if Receipt is None:
        return Decimal("0")
    return _sum(Receipt, "amount", handover_id=handover_id)


def needs_action_rows(user, role=None):
    return _memo(("agg", "needs_action_rows", (getattr(user,'pk',None), role)),
                 lambda: _needs_action_rows_impl(user, role))


def _needs_action_rows_impl(user, role=None):
    """Everything waiting for this person's decision, decided items
    excluded (Sarah 2026-12-29c 13-15). Confirmed/part-confirmed
    money is out; shortage_waiting_md waits for MD; cleaning
    differences carry action label Review."""
    from . import auth as _A
    role = role or _A.role_of(user)
    rows = []
    base = incoming_handovers(user)["needs_action"]
    for r in base:
        if r["type"] == "money-handovers" \
                and not r.get("dispute_stage"):
            confirmed = _money_confirmed_amount(r["id"])
            if confirmed > 0:
                continue  # decided send; shortfall stays owing
        rows.append(_enrich_row(r, actor=True))
    seen = {(r["type"], r["id"]) for r in rows}
    # Reject/return dispute: MD sends to GM, GM settles. Actor only.
    _want_stage = {"md": "against_waiting_md",
                   "gm": "with_gm_reconcile"}.get(role)
    if _want_stage:
        for r in _all_handover_rows():
            if r.get("dispute_stage") != _want_stage:
                continue
            if (r["type"], r["id"]) in seen:
                continue
            _handover_viewer(r, user, role)
            rows.append(_enrich_row(r, actor=True))
            seen.add((r["type"], r["id"]))
    cache = {}
    # Shortages waiting for MD (all record types).
    if role == "md":
        specs = [
            ("cleaning-jobs", "bag_stock.CleaningJob", "issued_by_id",
             None, "material", "shortage_qty", "bags"),
            ("production-handovers", "bag_stock.ProductionTransfer",
             "sent_by_id", "recipient_id", "material",
             "shortage_qty", "bags"),
            ("finished-handovers", "bag_stock.FinishedHandover",
             "sent_by_id", "recipient_id", "material",
             "shortage_qty", "packs"),
            ("sales-handovers", "bag_stock.SalesGoodsHandover",
             "sent_by_id", "recipient_id", "material",
             "shortage_qty", "packs"),
            ("warehouse-deliveries",
             "finished_store.WarehouseDelivery", "recorded_by_id",
             None, "material_type", "shortage_qty", "packs"),
            ("bran-collections", "api_v1.BranCollection",
             "recorded_by_id", "confirmed_by_id", "material",
             "shortage_qty", "bags"),
        ]
        for resource, label, sender_f, receiver_f, mat_f, qty_f, unit \
                in specs:
            model = _m(label)
            if model is None:
                continue
            for o in model.objects.filter(
                    status="shortage_waiting_md").order_by("-pk")[:500]:
                if (resource, o.pk) in seen:
                    continue
                sender_id = (getattr(o, "shortage_by_id", None)
                             or getattr(o, sender_f, None))
                receiver_id = (getattr(o, receiver_f, None)
                               if receiver_f else None)
                row = _handover_row(
                    resource, o, cache, sender_id, receiver_id,
                    getattr(o, mat_f, None), getattr(o, qty_f, 0), unit,
                    reason=getattr(o, "shortage_reason", "") or "")
                row["staff_name"] = (
                    getattr(o, "shortage_by_name", "")
                    or row["sender_name"])
                rows.append(_enrich_row(row, "Review"))
                seen.add((resource, o.pk))
        # Corrections / stock adjustments waiting for MD. Expenses
        # are complete on record and never appear here.
        Correction = _m("api_v1.RecordCorrection")
        if Correction is not None:
            for o in Correction.objects.filter(status="pending")[:500]:
                row = _handover_row(
                    "record-corrections", o, cache,
                    getattr(o, "requested_by_id", None), None,
                    getattr(o, "material", None),
                    getattr(o, "quantity", 0) or 0, "packs")
                row["staff_name"] = row["sender_name"]
                rows.append(_enrich_row(row, "Review"))
    # GM: cleaning count differences + milling review.
    if role == "gm":
        Job = _m("bag_stock.CleaningJob")
        if Job is not None:
            for o in Job.objects.filter(
                    counts_differ=True,
                    status__in=("in_progress", "needs_review"))[:500]:
                if ("cleaning-jobs", o.pk) in seen:
                    continue
                returned = _sum(_m("bag_stock.CleaningReturn"),
                                "clean_bags", job_id=o.pk)
                diff = (o.issued_bags or 0) - int(returned)
                row = _handover_row(
                    "cleaning-jobs", o, cache, o.issued_by_id, None,
                    o.material, diff, "bags")
                row["staff_name"] = o.cleaner or row["sender_name"]
                row["cleaner_name"] = o.cleaner
                rows.append(_enrich_row(row, "Review"))
                seen.add(("cleaning-jobs", o.pk))
        Milling = _m("bag_stock.MillingRecord")
        if Milling is not None:
            for o in Milling.objects.filter(
                    review_status="needs_review")[:500]:
                row = _handover_row(
                    "milling-records", o, cache, o.officer_id, None,
                    o.material, o.bags, "bags")
                rows.append(_enrich_row(row, "Review"))
    # Warehouse returns waiting for Finished Goods.
    if role == "finished_store":
        WR = _m("api_v1.WarehouseReturn")
        if WR is not None:
            for o in WR.objects.filter(
                    status__in=("pending", "partial")).order_by("-pk")[:500]:
                if ("warehouse-returns", o.pk) in seen:
                    continue
                row = _handover_row(
                    "warehouse-returns", o, cache, o.recorded_by_id,
                    None, o.material,
                    (o.packs or 0) - (o.accepted_packs or 0), "packs")
                row["warehouse_name"] = o.warehouse_name
                rows.append(_enrich_row(row, "Review"))
                seen.add(("warehouse-returns", o.pk))
    # Bran collections waiting for GM confirmation.
    if role == "gm":
        BC = _m("api_v1.BranCollection")
        if BC is not None:
            for o in BC.objects.filter(
                    status__in=("pending_gm", "partial")).order_by("-pk")[:500]:
                if ("bran-collections", o.pk) in seen:
                    continue
                row = _handover_row(
                    "bran-collections", o, cache, o.recorded_by_id,
                    user.pk, o.material,
                    (o.bags or 0) - (o.confirmed_bags or 0), "bags")
                rows.append(_enrich_row(row, "Accept", actor=True))
                seen.add(("bran-collections", o.pk))
    # Reverse-acceptance requests waiting for MD.
    if role == "md":
        RR = _m("api_v1.ReverseAcceptanceRequest")
        if RR is not None:
            for o in RR.objects.filter(status="pending").order_by("-pk")[:500]:
                if ("reverse-acceptance-requests", o.pk) in seen:
                    continue
                row = _handover_row(
                    "reverse-acceptance-requests", o, cache,
                    o.requested_by_id, user.pk, None, 0, "")
                row["reason"] = o.reason
                row["original_resource"] = o.resource
                row["original_record_id"] = o.record_id
                rows.append(_enrich_row(row, "Review"))
                seen.add(("reverse-acceptance-requests", o.pk))
    # Role counts: counter waits to count; MD waits to approve.
    RC = _m("api_v1.RoleChangeRequest")
    if RC is not None and role in ("gm", "md"):
        for o in RC.objects.filter(status__in=(
                "pending_count", "recount_requested",
                "pending_md_review")).order_by("-pk")[:200]:
            if ("role-changes", o.pk) in seen:
                continue
            _counter_is_md = o.role == "gm" or o.second_role == "gm"
            _mine = (role == "md" and o.status == "pending_md_review") or (
                o.status in ("pending_count", "recount_requested")
                and ((role == "md") == _counter_is_md))
            if not _mine:
                continue
            row = _handover_row(
                "role-changes", o, cache, o.requested_by_id, user.pk,
                None, 0, "")
            row["role_change_role"] = o.role
            rows.append(_enrich_row(row, "Review"))
            seen.add(("role-changes", o.pk))
    for r in rows:
        r["needs_action"] = True
        r["decided"] = False
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows


def _who_row(r, pending):
    from .serializers import plain_label
    row = _enrich_row(r)
    if r["type"] == "money-handovers":
        confirmed = _dec(r.get("confirmed_amount"))
        sent = _dec(r.get("sent_amount") or r.get("sent_quantity"))
        remaining = sent - confirmed
        row["sent_amount"] = _s(sent)
        row["confirmed_amount"] = _s(confirmed)
        row["remaining_amount"] = _s(remaining)
        if pending:
            row["quantity"] = _s(remaining)
            row["amount"] = _s(remaining)
            if 0 < confirmed < sent:
                row["status"] = "partial"
                row["status_label"] = "Partial"
                row["viewer_status"] = "partial"
        else:
            row["quantity"] = _s(sent)
            row["amount"] = _s(sent)
    if not pending and r["type"] != "money-handovers":
        # History quantity is what was received (or sent, when
        # nothing was received e.g. a confirmed return), never
        # the remainder left open (often zero once decided).
        _received = r.get("received_quantity")
        _sent = r.get("sent_quantity")
        row["quantity"] = num_qty(
            _received if _dec(_received) > 0 else _sent)
        row["quantity_basis"] = (
            "received" if _dec(_received) > 0 else "sent")
    elif pending:
        row["quantity_basis"] = "remaining"
    row["is_money"] = r["type"] == "money-handovers"
    row["is_goods"] = not row["is_money"]
    row["pending"] = pending
    row["open"] = pending
    row["decided"] = not pending
    row["history"] = not pending
    if not row.get("status_label"):
        row["status_label"] = plain_label(row.get("status"))
    if not row.get("viewer_status"):
        row["viewer_status"] = row.get("status")
    row["receipt_ref"] = row.get("receipt_number")
    return row


def _cleaning_rows(statuses, limit=500):
    cache = {}
    rows = []
    Job = _m("bag_stock.CleaningJob")
    if Job is None:
        return rows
    # One grouped query for returns (was one per job).
    Return = _m("bag_stock.CleaningReturn")
    returned_map = {}
    if Return is not None:
        returned_map = {row["job_id"]: row["t"] or 0 for row in
                        Return.objects.values("job_id")
                        .annotate(t=Sum("clean_bags"))}
    for o in Job.objects.filter(status__in=statuses) \
            .order_by("-pk")[:limit]:
        returned = returned_map.get(o.pk, 0)
        remaining = max((o.issued_bags or 0) - int(returned)
                        - (o.shortage_qty or 0), 0)
        qty = remaining if o.status == "in_progress" \
            else (o.shortage_qty or remaining)
        row = _handover_row(
            "cleaning-jobs", o, cache, o.issued_by_id, None,
            o.material, qty, "bags")
        row["receiver"] = {"id": None, "full_name": o.cleaner,
                           "username": ""}
        row["receiver_name"] = o.cleaner
        row["staff_name"] = o.cleaner
        row["sent_quantity"] = o.issued_bags
        row["received_quantity"] = int(returned)
        row["remaining_quantity"] = remaining
        rows.append(row)
    return rows


def who_holds_what():
    """Every OPEN handover, goods and money (2026-12-29d 4):
    pending/partial/disputed/review, waiting-for-GM/MD, shortage
    waiting for MD, and returned/rejected still waiting for the
    sender to confirm the return, plus bags with cleaners.
    Part-confirmed money stays here as Partial. Sender, receiver,
    quantity-or-amount, material, date, status and receipt ref on
    every row. Recent decided history: who_holds_history()."""
    def build():
        rows = [_who_row(r, pending=True)
                for r in _all_handover_rows(statuses=_OPEN_STATUSES)]
        for r in _cleaning_rows(("in_progress", "shortage_waiting_md")):
            row = _who_row(r, pending=True)
            row["action_label"] = (
                "Review" if r["status"] == "shortage_waiting_md"
                else "View")
            rows.append(row)
        rows.sort(key=lambda r: r.get("created_at") or "",
                  reverse=True)
        return rows
    return _memo(("who_holds_what",), build)


def who_holds_history(limit=100):
    """Recent decided handovers (completed/accepted/confirmed,
    resolved, return confirmed, closed with shortage), newest
    first, labelled with their real status. Same row shape as
    who_holds_what() with pending=False, decided=True."""
    limit = max(1, min(int(limit or 100), 500))

    def build():
        rows = [_who_row(r, pending=False) for r in
                _all_handover_rows(statuses=_HISTORY_STATUSES,
                                   limit=limit)]
        for r in _cleaning_rows(
                ("closed", "closed_with_shortage"), limit=limit):
            rows.append(_who_row(r, pending=False))
        rows.sort(key=lambda r: (r.get("decided_at")
                                 or r.get("created_at") or ""),
                  reverse=True)
        return rows[:limit]
    return _memo(("who_holds_history", limit), build)


def who_holds_payload(history_limit=100, month=None):
    pending = who_holds_what()
    history = who_holds_history(history_limit)
    from .month_scope import is_past_month
    if is_past_month(month):
        # History is the selected month's; pending is work waiting
        # now (operational queue, labelled as such).
        history = [h for h in history
                   if str(h.get("date") or h.get("created_at")
                          or "")[:7] == month]
    # Lean aliases only: each extra alias duplicates every row in
    # the JSON body. Oversight/staff-inventories add
    # pending_handovers for the existing app screens.
    return {"pending": pending,
            "who_holds_what": pending,
            "pending_count": len(pending),
            "open_count": len(pending),
            "month": month if is_past_month(month) else None,
            "history": history, "recent_history": history,
            "history_count": len(history)}


def custodians_payload(month=None):
    return _memo(("agg", "custodians_payload", (month,)),
                 lambda: _custodians_payload_impl(month))


def _custodians_payload_impl(month=None):
    """All custodians with real name/initials/role/holdings (22)."""
    User = _m("accounts.User")
    out = []
    if User is None:
        return out
    from . import auth as _A
    for u in User.objects.all().order_by("full_name", "id"):
        if not _A.role_of(u):
            continue
        figures = custodian_figures(u.pk, month=month)
        out.append(figures)
    return out
