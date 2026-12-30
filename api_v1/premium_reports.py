"""Premium report aggregates (Sarah item 8, 2026-12-30).

One server-side source of truth for the five rebuilt report pages:
Company flow, Money trail, Production report, Sales report and
Warehouse deliveries report. Each returns its own curated payload
(figures + named records) for a period or a chosen month, so the
app never aggregates raw lists client-side and figures match
Financial Performance / Report summary definitions:

- Revenue = packs SOLD (direct + Sales Managers/team + warehouse
  received + bran); goods merely sent out are not sales.
- Warehouse owed uses the snapshot price on each delivery; unpriced
  legacy packs stay unknown, never a fake zero.
- Money confirmed comes from MoneyHandoverReceipt rows, so a
  shortfall stays owing/Partial instead of disappearing.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.apps import apps
from django.db.models import Count, Sum
from django.utils import timezone

D0 = Decimal("0")
MATERIALS = ("maize", "wheat")


def _m(label):
    try:
        return apps.get_model(label)
    except Exception:
        return None


def _dec(v):
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


def _s(v):
    """Decimal/int -> plain string (money/quantities), None stays."""
    if v is None:
        return None
    d = _dec(v)
    return format(d, "f") if d is not None else str(v)


class _Names:
    def __init__(self):
        self.cache = {}

    def name(self, uid):
        if not uid:
            return None
        if uid not in self.cache:
            User = _m("accounts.User")
            u = User.objects.filter(pk=uid).first() if User else None
            self.cache[uid] = (
                (getattr(u, "full_name", "") or
                 getattr(u, "username", "") or None) if u else None)
        return self.cache[uid]


def period_bounds(params, today=None):
    """(name, start, end, month_key). month=YYYY-MM wins; period
    today/yesterday/week/last_week/month/custom/all; default week
    for the standalone report pages (reference Week|Month)."""
    today = today or timezone.localdate()
    params = params or {}
    if params.get("month"):
        from .changes_20261230 import parse_month
        b = parse_month(params["month"])
        if b:
            return f"month:{b[2]}", b[0], min(b[1], today) \
                if b[0] <= today else b[1], b[2]
    period = str(params.get("period") or "today").lower()
    week_start = today - timedelta(days=today.weekday())
    if period in ("today", "daily", "day"):
        return "today", today, today, None
    if period == "yesterday":
        d = today - timedelta(days=1)
        return "yesterday", d, d, None
    if period in ("week", "weekly"):
        return "week", week_start, today, None
    if period == "last_week":
        return "last_week", week_start - timedelta(days=7), \
            week_start - timedelta(days=1), None
    if period in ("month", "monthly"):
        return "month", today.replace(day=1), today, \
            today.strftime("%Y-%m")
    if period == "custom":
        def _d(*keys):
            for k in keys:
                if params.get(k):
                    try:
                        return date.fromisoformat(str(params[k])[:10])
                    except ValueError:
                        return None
            return None
        start = _d("start", "date_from", "from", "period_start")
        end = _d("end", "date_to", "to", "period_end")
        if start and end:
            if end < start:
                start, end = end, start
            return "custom", start, end, None
        return "today", today, today, None
    if period == "all":
        return "all", None, None, None
    return "today", today, today, None


def _meta(name, start, end, month):
    return {"period": name, "month": month,
            "period_start": start.isoformat() if start else None,
            "period_end": end.isoformat() if end else None}


def _qs(model, start, end, date_field="date", **flt):
    if model is None:
        return None
    qs = model.objects.filter(**flt)
    if start:
        qs = qs.filter(**{f"{date_field}__gte": start})
    if end:
        qs = qs.filter(**{f"{date_field}__lte": end})
    return qs


def _sum(model, field, start, end, date_field="date", **flt):
    qs = _qs(model, start, end, date_field, **flt)
    if qs is None:
        return D0
    return qs.aggregate(t=Sum(field))["t"] or D0


def _count(model, start, end, date_field="date", **flt):
    qs = _qs(model, start, end, date_field, **flt)
    return qs.count() if qs is not None else 0


def _by_mat(model, field, start, end, mat_field="material", **flt):
    return {m: _sum(model, field, start, end,
                    **{mat_field: m}, **flt) for m in MATERIALS}


def _mat_out(d):
    total = sum(d.values(), D0)
    return {"maize": _s(d.get("maize", D0)),
            "wheat": _s(d.get("wheat", D0)), "total": _s(total)}


def _row(names, *, id, reference, title, subtitle=None, material=None,
         quantity=None, quantity_label=None, amount=None, status=None,
         when=None, detail_screen=None, resource=None, extra=None):
    row = {"id": id, "reference": reference, "title": title,
           "subtitle": subtitle, "material": material,
           "quantity": _s(quantity), "quantity_label": quantity_label,
           "amount": _s(amount), "status": status,
           "date": when.isoformat() if hasattr(when, "isoformat")
           else when,
           "detail_screen": detail_screen, "resource": resource}
    if extra:
        row.update(extra)
    return row


def _status_label(status):
    return {
        "pending": "Pending", "waiting": "Waiting",
        "received": "Part received", "partial": "Part received",
        "in_progress": "In Progress", "needs_review": "Needs review",
        "closed": "Closed", "closed_with_shortage":
        "Closed with shortage", "shortage_waiting_md":
        "Shortage: waiting for MD", "accepted": "Received",
        "confirmed": "Confirmed", "completed": "Completed",
        "recorded": "Recorded", "returned": "Returned",
        "rejected": "Rejected", "normal": "Normal",
        "approved": "Approved", "full": "Paid in full",
        "part": "Part paid", "unpaid": "Owing",
    }.get(str(status or "").lower(), 
          str(status or "").replace("_", " ").title() or None)


# ---------------------------------------------------------- company flow
def company_flow(params=None):
    """Raw bought -> cleaned -> milled -> packs -> store -> sold,
    maize/wheat separate, period-scoped, with named stage records."""
    name, start, end, month = period_bounds(params)
    names = _Names()
    Raw = _m("procurement.RawMaterialReceipt")
    Job = _m("bag_stock.CleaningJob")
    Ret = _m("bag_stock.CleaningReturn")
    Transfer = _m("bag_stock.ProductionTransfer")
    Milling = _m("bag_stock.MillingRecord")
    Packaging = _m("bag_stock.PackagingRecord")
    Finished = _m("bag_stock.FinishedHandover")
    SalesGoods = _m("bag_stock.SalesGoodsHandover")
    Delivery = _m("finished_store.WarehouseDelivery")
    BranReceipt = _m("production.BranReceipt")
    BranSale = _m("production.BrandSale")

    def stage(key, label, unit, by_mat, records_count, caption):
        return {"key": key, "label": label, "unit": unit,
                "caption": caption, "records": records_count,
                **_mat_out(by_mat)}

    # Warehouse/sold figures share the Financial Performance basis.
    from .changes_20261230 import _fp_period
    fp = None
    if start and end:
        fp = _fp_period(start, end, month or name)
    sold_by_mat = {}
    revenue_by_mat = {}
    for m in MATERIALS:
        if fp:
            sold_by_mat[m] = _dec(
                fp["by_material"][m]["packs_sold"]["total"]) or D0
            revenue_by_mat[m] = _dec(
                fp["by_material"][m]["revenue"]["total"]) or D0
        else:
            sold_by_mat[m] = D0
            revenue_by_mat[m] = D0

    clean_returned = {}
    for m in MATERIALS:
        qs = _qs(Ret, start, end, job__material=m)
        clean_returned[m] = (qs.aggregate(t=Sum("clean_bags"))["t"]
                             or D0) if qs is not None else D0

    stages = [
        stage("raw_bought", "Raw bought", "bags",
              _by_mat(Raw, "num_bags", start, end, "material_type"),
              _count(Raw, start, end),
              "Bags received from suppliers"),
        stage("sent_to_clean", "Sent to cleaners", "bags",
              _by_mat(Job, "issued_bags", start, end),
              _count(Job, start, end), "Bags issued for cleaning"),
        stage("clean_returned", "Clean bags back", "bags",
              clean_returned, _count(Ret, start, end),
              "Clean bags returned and confirmed"),
        stage("to_production", "To production", "bags",
              _by_mat(Transfer, "received_bags", start, end),
              _count(Transfer, start, end),
              "Clean bags production accepted"),
        stage("milled", "Milled", "bags",
              _by_mat(Milling, "bags", start, end),
              _count(Milling, start, end), "Bags put through milling"),
        stage("powder", "Flour milled", "kg",
              _by_mat(Milling, "powder_kg", start, end),
              _count(Milling, start, end), "Flour produced, in kg"),
        stage("packs_made", "Packs made", "packs",
              _by_mat(Packaging, "packs", start, end),
              _count(Packaging, start, end),
              "10 kg packs packaged"),
        stage("to_finished_store", "Into finished store", "packs",
              _by_mat(Finished, "received_packs", start, end),
              _count(Finished, start, end),
              "Packs the finished store confirmed"),
        stage("to_sales_managers", "To Sales Managers", "packs",
              _by_mat(SalesGoods, "received_packs", start, end),
              _count(SalesGoods, start, end),
              "Packs Sales Managers accepted (not yet sold)"),
        stage("to_warehouses", "To warehouses", "packs",
              _by_mat(Delivery, "received_quantity", start, end,
                      "material_type"),
              _count(Delivery, start, end),
              "Packs warehouses received"),
        stage("sold", "Sold", "packs", sold_by_mat,
              None, "Packs sold: direct, Sales Managers, warehouses"),
    ]
    bran = {
        "received_bags": _mat_out(_by_mat(
            BranReceipt, "qty_sacks", start, end, "material_type")),
        "sold_bags": _mat_out(_by_mat(
            BranSale, "qty_sacks", start, end, "material_type")),
        # Revenue = money received, same as FP/sales basis.
        "revenue": _s(_sum(BranSale, "amount_cash", start, end)
                      + _sum(BranSale, "amount_transfer", start, end)),
        "revenue_basis": "money_received",
    }
    records = []
    if Raw is not None:
        for o in _qs(Raw, start, end).order_by("-date", "-id")[:15]:
            records.append(_row(
                names, id=o.pk, reference=o.reference_no or f"RAW-{o.pk}",
                title=o.supplier or "Supplier not named",
                subtitle="Raw receipt · " +
                (names.name(o.received_by_id) or "Raw store officer"),
                material=o.material_type, quantity=o.num_bags,
                quantity_label="bags", amount=o.total_cost,
                status=_status_label(o.cost_status), when=o.date,
                detail_screen=12, resource="raw-receipts"))
    if Job is not None:
        for o in _qs(Job, start, end).order_by("-date", "-id")[:15]:
            records.append(_row(
                names, id=o.pk, reference=f"CLN-{o.pk}",
                title=o.cleaner or "Cleaner not named",
                subtitle="Cleaning · issued by " +
                (names.name(o.issued_by_id) or "Raw store officer"),
                material=o.material, quantity=o.issued_bags,
                quantity_label="bags sent",
                status=_status_label(o.status), when=o.date,
                detail_screen=15, resource="cleaning-jobs"))
    if Milling is not None:
        for o in _qs(Milling, start, end).order_by("-date", "-id")[:15]:
            records.append(_row(
                names, id=o.pk, reference=f"MIL-{o.pk}",
                title="Milling · " +
                (names.name(o.officer_id) or "Production officer"),
                subtitle=f"{_s(o.bags)} bags in",
                material=o.material, quantity=o.powder_kg,
                quantity_label="kg flour",
                status=_status_label(o.review_status), when=o.date,
                detail_screen=31, resource="milling-records"))
    if Packaging is not None:
        for o in _qs(Packaging, start, end).order_by("-date", "-id")[:15]:
            records.append(_row(
                names, id=o.pk, reference=f"PKG-{o.pk}",
                title="Packaging · " +
                (names.name(o.officer_id) or "Production officer"),
                subtitle=f"{_s(o.powder_used_kg)} kg flour used",
                material=o.material, quantity=o.packs,
                quantity_label="packs", status="Normal", when=o.date,
                detail_screen=31, resource="packaging-records"))
    records.sort(key=lambda r: (r["date"] or "", r["id"]),
                 reverse=True)
    return {**_meta(name, start, end, month),
            "report": "company_flow", "stages": stages,
            "revenue_by_material": _mat_out(revenue_by_mat),
            "bran": bran, "records": records[:40],
            "financial": ({"total_revenue": fp["revenue"]["total"],
                           "net_profit": fp["net_profit"],
                           "money_collected": fp["money_collected"],
                           "money_still_owed": fp["money_still_owed"]}
                          if fp else None)}


# ------------------------------------------------------ production report
def production_report(params=None):
    name, start, end, month = period_bounds(params)
    names = _Names()
    Milling = _m("bag_stock.MillingRecord")
    Packaging = _m("bag_stock.PackagingRecord")
    Transfer = _m("bag_stock.ProductionTransfer")
    Finished = _m("bag_stock.FinishedHandover")
    by_material = {}
    for m in MATERIALS:
        bags = _sum(Milling, "bags", start, end, material=m)
        powder = _sum(Milling, "powder_kg", start, end, material=m)
        packs = _sum(Packaging, "packs", start, end, material=m)
        flour_used = _sum(Packaging, "powder_used_kg", start, end,
                          material=m)
        yield_kg = (powder / bags) if bags else None
        expected = bags * Decimal("83")
        by_material[m] = {
            "bags_received": _s(_sum(Transfer, "received_bags",
                                     start, end, material=m)),
            "bags_milled": _s(bags),
            "flour_kg": _s(powder),
            "expected_flour_kg": _s(expected),
            "yield_kg_per_bag": _s(yield_kg.quantize(
                Decimal("0.01"))) if yield_kg is not None else None,
            "yield_difference_kg": _s(powder - expected),
            "packs_made": _s(packs),
            "flour_used_kg": _s(flour_used),
            "packs_to_store": _s(_sum(Finished, "received_packs",
                                      start, end, material=m)),
            "milling_records": _count(Milling, start, end, material=m),
            "packaging_records": _count(Packaging, start, end,
                                        material=m),
            "needs_review": _count(Milling, start, end, material=m,
                                   review_status="needs_review"),
        }
    records = []
    if Milling is not None:
        for o in _qs(Milling, start, end).order_by("-date", "-id")[:30]:
            y = (Decimal(str(o.powder_kg)) / Decimal(str(o.bags))
                 if o.bags else None)
            records.append(_row(
                names, id=o.pk, reference=f"MIL-{o.pk}",
                title="Milling · " +
                (names.name(o.officer_id) or "Production officer"),
                subtitle=(f"{_s(o.bags)} bags · " +
                          (f"{_s(y.quantize(Decimal('0.1')))} kg per bag"
                           if y is not None else "yield unknown")),
                material=o.material, quantity=o.powder_kg,
                quantity_label="kg flour",
                status=_status_label(o.review_status), when=o.date,
                detail_screen=31, resource="milling-records"))
    if Packaging is not None:
        for o in _qs(Packaging, start, end).order_by("-date", "-id")[:30]:
            records.append(_row(
                names, id=o.pk, reference=f"PKG-{o.pk}",
                title="Packaging · " +
                (names.name(o.officer_id) or "Production officer"),
                subtitle=f"{_s(o.powder_used_kg)} kg flour used",
                material=o.material, quantity=o.packs,
                quantity_label="packs", status="Normal", when=o.date,
                detail_screen=31, resource="packaging-records"))
    records.sort(key=lambda r: (r["date"] or "", r["id"]),
                 reverse=True)
    totals = {
        "bags_milled": _s(sum((_dec(v["bags_milled"]) or D0)
                              for v in by_material.values())),
        "flour_kg": _s(sum((_dec(v["flour_kg"]) or D0)
                           for v in by_material.values())),
        "packs_made": _s(sum((_dec(v["packs_made"]) or D0)
                             for v in by_material.values())),
        "needs_review": sum(v["needs_review"]
                            for v in by_material.values()),
    }
    return {**_meta(name, start, end, month),
            "report": "production", "by_material": by_material,
            "totals": totals, "records": records[:40],
            "expected_kg_per_bag": "83"}


# ----------------------------------------------------------- sales report
def sales_report(params=None):
    """Channels + materials + Mon-Sun, same basis as Financial
    Performance (sold packs only; warehouse = received at snapshot
    price, no commission)."""
    name, start, end, month = period_bounds(params)
    names = _Names()
    Reported = _m("commerce.ReportedSale")
    Team = _m("sales.SalesResult")
    Direct = _m("sales.DirectSalePayment")
    BranSale = _m("production.BrandSale")
    from .changes_20261230 import _fp_period, warehouse_accounts
    fp = _fp_period(start, end, month or name) if start and end else None

    channels = []
    if fp:
        for key, label in (("direct", "Direct sales"),
                           ("sales_managers", "Sales Managers"),
                           ("warehouse", "Warehouses")):
            packs = sum((_dec(fp["by_material"][m]["packs_sold"][key])
                         or D0) for m in MATERIALS)
            revenue = sum((_dec(fp["by_material"][m]["revenue"][key])
                           or D0) for m in MATERIALS)
            channels.append({
                "key": key, "label": label, "packs": _s(packs),
                "revenue": _s(revenue),
                "by_material": {
                    m: {"packs": fp["by_material"][m]
                        ["packs_sold"][key],
                        "revenue": fp["by_material"][m]
                        ["revenue"][key]} for m in MATERIALS},
                "commission": ("0" if key == "warehouse" else None),
            })
        channels.append({
            "key": "bran", "label": "Bran sales",
            # Bags, not packs: packs stays 0 so channel packs sum
            # to total packs; bags carry the bran quantity.
            "bags": _s(_sum(BranSale, "qty_sacks", start, end)),
            "packs": "0",
            "unit": "bags",
            "revenue": fp["bran_revenue"], "by_material": {
                m: {"bags": _s(_sum(BranSale, "qty_sacks", start, end,
                                    material_type=m)),
                    "packs": "0",
                    "revenue": _s(
                        _sum(BranSale, "amount_cash", start, end,
                             material_type=m)
                        + _sum(BranSale, "amount_transfer", start,
                               end, material_type=m))}
                for m in MATERIALS},
            "commission": None})
    # Sales by day: Monday..Sunday aggregates (Sarah item F/33),
    # computed here so the seven rows always sum to the total.
    by_day = []
    day_names = ["Monday", "Tuesday", "Wednesday", "Thursday",
                 "Friday", "Saturday", "Sunday"]
    day_totals = {m: [D0] * 7 for m in MATERIALS}
    if start and end:
        def add_rows(model, date_field, mat_field, amount_field, **flt):
            qs = _qs(model, start, end, date_field, **flt)
            if qs is None:
                return
            for d, mat, amt in qs.values_list(
                    date_field, mat_field, amount_field):
                if d and mat in MATERIALS and amt is not None:
                    day_totals[mat][d.weekday()] += Decimal(str(amt))
        add_rows(Reported, "date", "material", "total")
        add_rows(Team, "date", "material_type", "gross_value",
                 is_corrected=False)
        add_rows(Direct, "date", "material_type", "total_sale_value",
                 status__in=("completed", "confirmed"))
        # Warehouse revenue = money recorded on results.
        WP = _m("api_v1.WarehousePayment")
        add_rows(WP, "date", "material", "amount")
        # Bran revenue = money actually received.
        if BranSale is not None:
            for d, mat, cash, transfer in _qs(
                    BranSale, start, end).values_list(
                    "date", "material_type", "amount_cash",
                    "amount_transfer"):
                if d and mat in MATERIALS:
                    day_totals[mat][d.weekday()] += (
                        Decimal(str(cash or 0))
                        + Decimal(str(transfer or 0)))
    for i, label in enumerate(day_names):
        mz, wh = day_totals["maize"][i], day_totals["wheat"][i]
        by_day.append({"day": label, "maize": _s(mz), "wheat": _s(wh),
                       "total": _s(mz + wh)})
    records = []
    if Reported is not None:
        for o in _qs(Reported, start, end).order_by("-date", "-id")[:25]:
            paid = _dec(o.amount_paid)
            records.append(_row(
                names, id=o.pk, reference=f"SAL-{o.pk}",
                title=o.buyer or "Customer not named",
                subtitle="Sales Manager sale · " +
                (names.name(o.recorded_by_id) or "Sales manager"),
                material=o.material, quantity=o.packs,
                quantity_label="packs", amount=o.total,
                status=_status_label(o.payment_status), when=o.date,
                detail_screen=58, resource="reported-sales",
                extra={"paid": _s(paid),
                       "balance": _s(Decimal(str(o.total or 0)) - paid)
                       if paid is not None else None,
                       "commission": _s(o.commission_amount)}))
    if Direct is not None:
        for o in _qs(Direct, start, end,
                     status__in=("completed", "confirmed")
                     ).order_by("-date", "-id")[:25]:
            records.append(_row(
                names, id=o.pk, reference=f"DSL-{o.pk}",
                title=o.buyer_name or "Customer not named",
                subtitle="Direct sale · " +
                (names.name(o.recorded_by_id) or "General manager"),
                material=o.material_type, quantity=o.qty_sold,
                quantity_label="packs", amount=o.total_sale_value,
                status=_status_label(o.status), when=o.date,
                detail_screen=73, resource="direct-sales",
                extra={"balance": _s(o.balance)}))
    if BranSale is not None:
        for o in _qs(BranSale, start, end).order_by("-date", "-id")[:15]:
            records.append(_row(
                names, id=o.pk, reference=f"BRN-{o.pk}",
                title=o.buyer_name or "Bran buyer not named",
                subtitle="Bran sale · " +
                (names.name(o.recorded_by_id) or "Raw store officer"),
                material=o.material_type, quantity=o.qty_sacks,
                quantity_label="bags", amount=o.total_amount,
                status="Recorded", when=o.date,
                detail_screen=21, resource="bran/sales"))
    records.sort(key=lambda r: (r["date"] or "", r["id"]),
                 reverse=True)
    return {**_meta(name, start, end, month), "report": "sales",
            "channels": channels,
            "by_material": (fp["by_material"] if fp else {}),
            "total_revenue": fp["revenue"]["total"] if fp else None,
            "total_packs": (_s(sum(
                (_dec(c["packs"]) or D0) for c in channels))
                if channels else None),
            "basis": ("Direct completed/confirmed + Sales "
                      "Managers/team not corrected + warehouse "
                      "results; revenue also includes bran money "
                      "received (bran bags separate, not packs)."),
            "commission_total": fp["commission"] if fp else None,
            "bonus_total": fp["bonus"] if fp else None,
            "money_collected": fp["money_collected"] if fp else None,
            "money_still_owed": fp["money_still_owed"] if fp else None,
            "gross_profit": fp["gross_profit"] if fp else None,
            "net_profit": fp["net_profit"] if fp else None,
            "sales_by_day": by_day, "records": records[:40]}


# ------------------------------------------------------------ money trail
def money_trail(params=None, role=None):
    """Where company money is: collected, handed over, confirmed,
    still owing — by route, with named handover records."""
    name, start, end, month = period_bounds(params)
    names = _Names()
    Money = _m("commerce.MoneyHandover")
    Receipt = _m("commerce.MoneyHandoverReceipt")
    Expense = _m("pricing.OperationalExpense")
    from .changes_20261230 import _fp_period, warehouse_accounts
    fp = _fp_period(start, end, month or name) if start and end else None

    routes = []
    for route, label in (("sales_to_gm", "Sales Managers to GM"),
                         ("gm_to_md", "GM to Managing Director")):
        sent = _sum(Money, "amount", start, end, route=route,
                    status__in=("pending", "confirmed", "review",
                                "partial"))
        confirmed = D0
        if Receipt is not None:
            qs = Receipt.objects.filter(handover__route=route)
            if start:
                qs = qs.filter(created_at__date__gte=start)
            if end:
                qs = qs.filter(created_at__date__lte=end)
            confirmed = qs.aggregate(t=Sum("amount"))["t"] or D0
        pending = _sum(Money, "amount", start, end, route=route,
                       status__in=("pending", "review"))
        routes.append({"key": route, "label": label,
                       "sent": _s(sent), "confirmed": _s(confirmed),
                       "pending": _s(pending),
                       "records": _count(Money, start, end,
                                         route=route)})
    wh = warehouse_accounts(month) if month else warehouse_accounts()
    records = []
    if Money is not None:
        for o in _qs(Money, start, end).order_by("-date", "-id")[:40]:
            confirmed = D0
            if Receipt is not None:
                confirmed = Receipt.objects.filter(
                    handover_id=o.pk).aggregate(
                    t=Sum("amount"))["t"] or D0
            records.append(_row(
                names, id=o.pk,
                reference=o.reference or f"MNY-{o.pk}",
                title=(names.name(o.sender_id) or "Sender") + " → " +
                (names.name(o.recipient_id) or "Receiver"),
                subtitle=("Money handover · " +
                          str(o.method or "").title()).strip(" ·"),
                amount=o.amount, status=_status_label(o.status),
                when=o.date, detail_screen=62,
                resource="money-handovers",
                extra={"confirmed": _s(confirmed),
                       "still_to_confirm": _s(
                           max(Decimal(str(o.amount or 0)) - confirmed,
                               D0)),
                       "route": o.route,
                       "expected": _s(o.expected_amount)}))
    expenses = []
    if Expense is not None and role != "gm":  # GM: no expenses at all
        for o in _qs(Expense, start, end).order_by("-date", "-id")[:20]:
            expenses.append(_row(
                names, id=o.pk, reference=f"EXP-{o.pk}",
                title=o.description or o.category or "Expense",
                subtitle="Recorded by " +
                (names.name(o.recorded_by_id) or "Managing Director"),
                amount=o.amount, status=_status_label(o.status),
                when=o.date, detail_screen=216, resource="expenses"))
    return {**_meta(name, start, end, month), "report": "money_trail",
            "routes": routes,
            "revenue": fp["revenue"]["total"] if fp else None,
            "money_collected": fp["money_collected"] if fp else None,
            "money_still_owed": fp["money_still_owed"] if fp else None,
            "commission_total": fp["commission"] if fp else None,
            "expenses_total": (fp["expenses"] if fp and role != "gm"
                               else None),
            "warehouse_outstanding": _s(sum(
                (_dec(a.get("outstanding")) or D0)
                for a in wh)),
            "warehouse_outstanding_scope": (
                "month_end" if month else "all_time_now"),
            "records": records, "expenses": expenses}


# ------------------------------------------------- warehouse deliveries
def deliveries_report(params=None):
    name, start, end, month = period_bounds(params)
    names = _Names()
    Delivery = _m("finished_store.WarehouseDelivery")
    from .changes_20261230 import _delivery_owed, warehouse_accounts
    by_material = {}
    for m in MATERIALS:
        sent = _sum(Delivery, "quantity", start, end, material_type=m)
        received = _sum(Delivery, "received_quantity", start, end,
                        material_type=m)
        shortage = _sum(Delivery, "shortage_qty", start, end,
                        material_type=m)
        owed = D0
        unpriced = 0
        if Delivery is not None:
            for d in _qs(Delivery, start, end, material_type=m,
                         status__in=("accepted", "partial",
                                     "closed_with_shortage",
                                     "shortage_waiting_md")):
                _recv, o = _delivery_owed(d)
                if o is None:
                    unpriced += _recv
                else:
                    owed += o
        by_material[m] = {
            "sent_packs": _s(sent), "received_packs": _s(received),
            "pending_packs": _s(max(sent - received - shortage, D0)),
            "shortage_packs": _s(shortage), "amount_owed": _s(owed),
            "unpriced_packs": unpriced,
            "deliveries": _count(Delivery, start, end, material_type=m),
            "waiting": _count(Delivery, start, end, material_type=m,
                              status__in=("pending", "recorded")),
        }
    wh = warehouse_accounts(month) if month else warehouse_accounts()
    records = []
    if Delivery is not None:
        for o in _qs(Delivery, start, end).order_by("-date", "-id")[:40]:
            _recv, owed = _delivery_owed(o)
            records.append(_row(
                names, id=o.pk, reference=f"DLV-{o.pk}",
                title=o.warehouse_name or o.delivery_name or
                "Warehouse not named",
                subtitle=("Driver " + o.driver_name
                          if o.driver_name else "Warehouse delivery") +
                (" · " + o.state if o.state else ""),
                material=o.material_type, quantity=o.quantity,
                quantity_label="packs sent", amount=owed,
                status=_status_label(o.status), when=o.date,
                detail_screen=47, resource="warehouse-deliveries",
                extra={"received_packs": _s(o.received_quantity),
                       "shortage_packs": _s(o.shortage_qty),
                       "unit_price": _s(o.unit_price),
                       "receiver_name": o.supply_to or None,
                       "recorded_by_name":
                       names.name(o.recorded_by_id)}))
    return {**_meta(name, start, end, month),
            "report": "deliveries", "by_material": by_material,
            "accounts": wh,
            "totals": {
                "outstanding": _s(sum((_dec(a.get("outstanding")) or D0)
                                      for a in wh)),
                "amount_paid": _s(sum((_dec(a.get("amount_paid")) or D0)
                                      for a in wh)),
                "packs_received": sum(a.get("packs_received", 0)
                                      for a in wh)},
 "records": records}
