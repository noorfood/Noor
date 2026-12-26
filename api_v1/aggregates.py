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


def stock_balances():
    Raw = _m("procurement.RawMaterialReceipt")
    Job = _m("bag_stock.CleaningJob"); Ret = _m("bag_stock.CleaningReturn")
    Transfer = _m("bag_stock.ProductionTransfer")
    Milling = _m("bag_stock.MillingRecord"); Packaging = _m("bag_stock.PackagingRecord")
    Finished = _m("bag_stock.FinishedHandover"); SalesH = _m("bag_stock.SalesGoodsHandover")
    WarehouseDel = _m("finished_store.WarehouseDelivery")
    Reported = _m("commerce.ReportedSale"); Dist = _m("sales.SalesDistributionRecord")
    Result = _m("sales.SalesResult")

    raw_in = _sum(Raw, "num_bags"); to_cleaning = _sum(Job, "issued_bags")
    clean_back = _sum(Ret, "clean_bags")
    # Pending/rejected production handovers stay in the clean store;
    # only accepted bags have left the sender.
    to_prod = _sum(Transfer, "bags", status="accepted")
    prod_accepted = to_prod
    milled_bags = _sum(Milling, "bags"); powder_kg = _sum(Milling, "powder_kg")
    packed = _sum(Packaging, "packs"); powder_used = _sum(Packaging, "powder_used_kg")
    finished_sent = _sum(Finished, "received_packs")
    finished_received = _sum(Finished, "received_packs")
    sales_sent = _sum(SalesH, "packs", status__in=("received", "resolved"))
    sales_received = _sum(SalesH, "packs", status__in=("received", "resolved"))
    warehouse_qty = _sum(WarehouseDel, "quantity", status="accepted")
    reported_packs = _sum(Reported, "packs"); distributed = _sum(Dist, "qty_given")
    returned = _sum(Result, "qty_returned")

    return {
        "basis": "Recorded movements only; negative means records are missing, not hidden stock.",
        "raw_store": {"bags_received": _s(raw_in), "bags_issued_to_cleaning": _s(to_cleaning),
                      "balance_bags": _s(raw_in - to_cleaning),
                      "by_material_received": _by_material(Raw, "num_bags", "material_type")},
        "clean_store": {"clean_bags_returned": _s(clean_back), "bags_sent_to_production": _s(to_prod),  # accepted only
                        "balance_bags": _s(clean_back - to_prod),
                        "cleaning_jobs_open": _count(Job, status="in_progress"),
                        "cleaning_jobs_needs_review": _count(Job, status="needs_review")},
        "production": {"bags_accepted": _s(prod_accepted), "bags_milled": _s(milled_bags),
                       "balance_bags": _s(prod_accepted - milled_bags),
                       "powder_kg_produced": _s(powder_kg), "powder_kg_used": _s(powder_used),
                       "powder_balance_kg": _s(powder_kg - powder_used),
                       "packs_produced": _s(packed), "packs_sent_to_finished": _s(finished_sent),
                       "finished_balance_packs": _s(packed - finished_sent)},
        "finished_store": {"packs_received": _s(finished_received),
                           "packs_sent_to_sales": _s(sales_sent),
                           "packs_delivered_to_warehouses": _s(warehouse_qty),
                           "balance_packs": _s(finished_received - sales_sent - warehouse_qty)},
        "sales_manager": {"packs_received": _s(sales_received),
                          "packs_reported_sold": _s(reported_packs),
                          "packs_distributed_to_team": _s(distributed),
                          "packs_returned_by_team": _s(returned),
                          "balance_packs": _s(sales_received - reported_packs - distributed + returned)},
    }


def money_summary():
    Handover = _m("commerce.MoneyHandover"); Receipt = _m("commerce.MoneyHandoverReceipt")
    Reported = _m("commerce.ReportedSale"); CustPay = _m("commerce.ReportedCustomerPayment")
    Direct = _m("sales.DirectSalePayment"); Expense = _m("pricing.OperationalExpense")
    sent = _sum(Handover, "amount", status__in=("pending", "confirmed", "review"))
    received = _sum(Receipt, "amount")
    rep_total = _sum(Reported, "total"); cust_paid = _sum(CustPay, "amount")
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
        "direct_sales": {"total_value": _s(_sum(Direct, "total_sale_value")),
                         "balance_owed": _s(_sum(Direct, "balance")),
                         "pending_md_count": _count(Direct, status="pending_md"),
                         "confirmed_count": _count(Direct, status="confirmed")},
        "expenses": {"approved_total": _s(_sum(Expense, "amount", status="approved")),
                     "pending_total": _s(_sum(Expense, "amount", status="pending")),
                     "pending_count": _count(Expense, status="pending")},
    }


def customer_balances():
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
    if Reported is not None:
        for sale in Reported.objects.all()[:5000]:
            buyer = (sale.buyer or "").strip() or "(no buyer name)"
            total_by_buyer[buyer] += Decimal(str(sale.total or 0))
            outstanding_by_buyer[buyer] += Decimal(str(sale.total or 0)) - paid_by_sale.get(sale.pk, Decimal("0"))
    direct_by_buyer = defaultdict(Decimal)
    if Direct is not None:
        for row in Direct.objects.values("buyer_name").annotate(t=Sum("balance")):
            direct_by_buyer[(row["buyer_name"] or "").strip() or "(no buyer name)"] += Decimal(str(row["t"] or 0))
    customers = []
    seen = set()
    for rec in ApiRecord.objects.filter(kind="customers")[:1000]:
        p = rec.payload or {}; name = str(p.get("name") or "").strip()
        seen.add(name)
        out = outstanding_by_buyer.get(name, Decimal("0")) + direct_by_buyer.get(name, Decimal("0"))
        customers.append({"customer_id": rec.pk, "name": name, "phone": p.get("phone", ""),
                          "credit_limit": str(p.get("credit_limit") or ""),
                          "sales_total": _s(total_by_buyer.get(name, Decimal("0"))),
                          "outstanding_balance": _s(out)})
    for name in sorted(set(outstanding_by_buyer) | set(direct_by_buyer)):
        if name not in seen:
            out = outstanding_by_buyer.get(name, Decimal("0")) + direct_by_buyer.get(name, Decimal("0"))
            if out or total_by_buyer.get(name):
                customers.append({"customer_id": None, "name": name, "phone": "",
                                  "credit_limit": "", "sales_total": _s(total_by_buyer.get(name, Decimal("0"))),
                                  "outstanding_balance": _s(out)})
    total_out = sum((Decimal(c["outstanding_balance"]) for c in customers), Decimal("0"))
    return {"customers": customers, "total_outstanding": _s(total_out),
            "basis": "Reported sales total minus customer payments, plus direct-sale balance, matched by buyer name."}


def aged_handovers():
    today = timezone.localdate()
    specs = [
        ("production_handovers", "bag_stock.ProductionTransfer", ("pending",)),
        ("finished_handovers", "bag_stock.FinishedHandover", ("pending", "partial", "disputed")),
        ("sales_handovers", "bag_stock.SalesGoodsHandover", ("pending", "disputed")),
        ("money_handovers", "commerce.MoneyHandover", ("pending", "review")),
        ("warehouse_deliveries", "finished_store.WarehouseDelivery", ("pending",)),
        ("direct_sales_pending_md", "sales.DirectSalePayment", ("pending_md",)),
        ("expenses_pending", "pricing.OperationalExpense", ("pending",)),
        ("cleaning_jobs_open", "bag_stock.CleaningJob", ("in_progress", "needs_review")),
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
                d = getattr(obj, "date", None) or (obj.created_at.date() if getattr(obj, "created_at", None) else today)
                age = max(0, (today - d).days)
                key = "0_1_days" if age <= 1 else "2_3_days" if age <= 3 else "4_7_days" if age <= 7 else "over_7_days"
                buckets[key] += 1
                items.append({"id": obj.pk, "status": getattr(obj, "status", ""),
                              "date": d.isoformat(), "age_days": age})
        detail[name] = {"count": len(items), "items": items[:50]}
    return {"buckets": buckets, "by_type": detail,
            "total_waiting": sum(buckets.values())}


def oversight_counts():
    from .models import ApiRecord, CommissionStatementRecord
    aged = aged_handovers()
    return {
        "waiting_total": aged["total_waiting"], "aged_buckets": aged["buckets"],
        "stock_adjustments_pending": ApiRecord.objects.filter(
            kind="stock-adjustments", status__in=("recorded", "pending", "needs_review")).count(),
        "corrections_pending": _count(_m("commerce.MoneyCorrectionRequest"), status="pending"),
        # History only: commission is retained at sale, nothing payable.
        "commission_statements_pending": CommissionStatementRecord.objects.filter(status="pending").count(),
        "target_rewards_pending": _count(_m("pricing.SalesTarget"),
                                         reward_status="pending",
                                         target_hit_at__isnull=False),
        "commission_statements_approved_unpaid": CommissionStatementRecord.objects.filter(status="approved").count(),
        "milling_waiting_review": _count(_m("bag_stock.MillingRecord"), review_status="needs_review"),
        "packaging_waiting_review": _count(_m("bag_stock.PackagingRecord"), review_status="needs_review"),
        "money": money_summary(),
        "stock": stock_balances(),
    }


def dashboard_figures(role, user):
    today = timezone.localdate()
    stock = stock_balances(); money = money_summary(); aged = aged_handovers()
    figures = {"stock": stock, "money": money, "aged_buckets": aged["buckets"],
               "waiting_total": aged["total_waiting"]}
    uid = user.pk
    if role == "raw_store":
        figures["mine"] = {
            "receipts_today": _count(_m("procurement.RawMaterialReceipt"), received_by_id=uid, date=today),
            "cleaning_jobs_open": _count(_m("bag_stock.CleaningJob"), issued_by_id=uid, status="in_progress"),
            "transfers_waiting": _count(_m("bag_stock.ProductionTransfer"), sent_by_id=uid, status="pending")}
    elif role == "production":
        figures["mine"] = {
            "incoming_waiting": _count(_m("bag_stock.ProductionTransfer"), recipient_id=uid, status="pending"),
            "milling_today": _count(_m("bag_stock.MillingRecord"), officer_id=uid, date=today),
            "packaging_today": _count(_m("bag_stock.PackagingRecord"), officer_id=uid, date=today),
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
            "sales_today": _count(_m("commerce.ReportedSale"), recorded_by_id=uid, date=today),
            "money_waiting": _count(_m("commerce.MoneyHandover"), sender_id=uid, status="pending"),
            "customer_outstanding": customer_balances()["total_outstanding"]}
    elif role in ("gm", "md"):
        figures["oversight"] = oversight_counts()
    return figures


def report_figures(path, user, role, params=None):
    params = params or {}
    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    Reported = _m("commerce.ReportedSale"); Direct = _m("sales.DirectSalePayment")
    Milling = _m("bag_stock.MillingRecord"); Packaging = _m("bag_stock.PackagingRecord")
    Delivery = _m("finished_store.WarehouseDelivery")
    if "weekly" in path:
        return {"week_start": week_start.isoformat(), "week_end": today.isoformat(),
                "reported_sales_total": _s(_sum(Reported, "total", date__gte=week_start)),
                "reported_sales_count": _count(Reported, date__gte=week_start),
                "direct_sales_total": _s(_sum(Direct, "total_sale_value", date__gte=week_start)),
                "packs_produced": _s(_sum(Packaging, "packs", date__gte=week_start)),
                "money": money_summary(),
                **period_handovers(week_start, today, user=user, role=role),
                "factory": factory_activity(week_start, today,
                                            user=user, role=role)}
    if "sales-manager" in path:
        uid = user.pk
        return {"reported_sales_total": _s(_sum(Reported, "total", recorded_by_id=uid)),
                "reported_sales_count": _count(Reported, recorded_by_id=uid),
                "packs_received": _s(_sum(_m("bag_stock.SalesGoodsHandover"), "packs",
                                           recipient_id=uid, status__in=("received", "resolved"))),
                "customer_outstanding": customer_balances()["total_outstanding"]}
    if path.endswith("/reports/sales/"):
        return {"reported_sales_total": _s(_sum(Reported, "total")),
                "reported_sales_count": _count(Reported),
                "direct_sales_total": _s(_sum(Direct, "total_sale_value")),
                "direct_balance_owed": _s(_sum(Direct, "balance")),
                "customer_outstanding": customer_balances()["total_outstanding"]}
    if "production" in path:
        return {"bags_milled": _s(_sum(Milling, "bags")), "powder_kg": _s(_sum(Milling, "powder_kg")),
                "packs_produced": _s(_sum(Packaging, "packs")),
                "milling_waiting_review": _count(Milling, review_status="needs_review"),
                "packaging_waiting_review": _count(Packaging, review_status="needs_review"),
                "stock": stock_balances()["production"]}
    if "deliveries" in path:
        return {"pending": _count(Delivery, status="pending"),
                "accepted": _count(Delivery, status="accepted"),
                "rejected": _count(Delivery, status="rejected"),
                "quantity_accepted": _s(_sum(Delivery, "quantity", status="accepted"))}
    if "monthly" in path:
        month_start = today.replace(day=1)
        return {"month_start": month_start.isoformat(),
                "reported_sales_total": _s(_sum(Reported, "total", date__gte=month_start)),
                "direct_sales_total": _s(_sum(Direct, "total_sale_value", date__gte=month_start)),
                "packs_produced": _s(_sum(Packaging, "packs", date__gte=month_start)),
                "expenses_approved": _s(_sum(_m("pricing.OperationalExpense"), "amount",
                                              status="approved", date__gte=month_start)),
                **period_handovers(month_start, today, user=user, role=role),
                "factory": factory_activity(month_start, today,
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
        out["factory"] = factory_activity(on, on, user=user, role=role)
        return out
    # company-flow / reports index = report summary. Owner
    # 2026-12-26: handovers live here (daily/weekly/monthly/all),
    # visible to MD and GM — not a separate daily report.
    period = str((params or {}).get("period") or "all").lower()
    if period in ("daily", "today", "day"):
        start = end = today
    elif period in ("weekly", "week"):
        start, end = week_start, today
    elif period in ("monthly", "month"):
        start, end = today.replace(day=1), today
    else:
        period, start, end = "all", None, None
    return {"period": period,
            "period_start": start.isoformat() if start else None,
            "period_end": end.isoformat() if end else None,
            "stock": stock_balances(), "money": money_summary(),
            "aged_buckets": aged_handovers()["buckets"],
            **period_handovers(start, end, user=user, role=role),
            "factory": factory_activity(start, end, user=user, role=role)}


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
     ("supply_to", "driver_name", "state", "warehouse_id")),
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
            row[f] = v if isinstance(v, (str, int, bool)) or v is None \
                else str(v)
        out["rows"].append(row)
    return out


def factory_activity(start=None, end=None, user=None, role=None):
    """Complete factory activity in a period. MD/GM see everything;
    other roles see only their own rows. Stock/money positions and
    aged/waiting items are current snapshots, included every period."""
    cache = {}
    sections = {spec[0]: _section(spec, start, end, user, role, cache)
                for spec in _SECTION_SPECS}
    aged = aged_handovers()
    return {
        "sections": list(sections.keys()) + [
            "handovers", "stock_positions", "money_positions",
            "aged_waiting"],
        "activity": sections,
        "stock_positions": stock_balances(),
        "money_positions": {**money_summary(),
                            "customer_outstanding":
                            customer_balances()["total_outstanding"]},
        "aged_waiting": aged,
    }


def team_ledger(person_id):
    Dist = _m("sales.SalesDistributionRecord"); Result = _m("sales.SalesResult")
    return {"sales_person_id": person_id,
            "packs_given": _s(_sum(Dist, "qty_given", sales_person_id=person_id)),
            "packs_sold": _s(_sum(Result, "qty_sold", sales_person_id=person_id)),
            "packs_returned": _s(_sum(Result, "qty_returned", sales_person_id=person_id)),
            "gross_value": _s(_sum(Result, "gross_value", sales_person_id=person_id)),
            "amount_returned": _s(_sum(Result, "amount_returned", sales_person_id=person_id)),
            "net_due_to_company": _s(_sum(Result, "net_due_to_company", sales_person_id=person_id))}


def custodian_figures(user_id):
    return {
        "user_id": user_id,
        "production_waiting": _count(_m("bag_stock.ProductionTransfer"), recipient_id=user_id, status="pending"),
        "finished_waiting": _count(_m("bag_stock.FinishedHandover"), recipient_id=user_id, status__in=("pending", "partial", "disputed")),
        "sales_waiting": _count(_m("bag_stock.SalesGoodsHandover"), recipient_id=user_id, status__in=("pending", "disputed")),
        "money_waiting": _count(_m("commerce.MoneyHandover"), recipient_id=user_id, status="pending"),
        "money_sent_waiting": _count(_m("commerce.MoneyHandover"), sender_id=user_id, status="pending"),
    }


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
        "status": getattr(obj, "status", ""),
        "date": obj.date.isoformat() if getattr(obj, "date", None) else None,
        "created_at": obj.created_at.isoformat()
        if getattr(obj, "created_at", None) else None,
        "decided_at": obj.decided_at.isoformat()
        if getattr(obj, "decided_at", None) else None,
        "reason": reason or getattr(obj, "reason", "") or
        getattr(obj, "rejection_reason", "") or "",
    }


def num_qty(v):
    try:
        d = Decimal(str(v or 0))
    except Exception:
        return 0
    return int(d) if d == d.to_integral_value() else float(d)


def _all_handover_rows():
    cache = {}
    rows = []
    Transfer = _m("bag_stock.ProductionTransfer")
    for o in Transfer.objects.all().order_by("-pk")[:1000]:
        rows.append(_handover_row(
            "production-handovers", o, cache, o.sent_by_id, o.recipient_id,
            o.material, o.bags, "bags"))
    Finished = _m("bag_stock.FinishedHandover")
    for o in Finished.objects.all().order_by("-pk")[:1000]:
        row = _handover_row(
            "finished-handovers", o, cache, o.sent_by_id, o.recipient_id,
            o.material, o.packs, "packs")
        row["received_packs"] = o.received_packs
        row["pack_size_kg"] = num_qty(o.pack_size_kg)
        rows.append(row)
    Sales = _m("bag_stock.SalesGoodsHandover")
    for o in Sales.objects.all().order_by("-pk")[:1000]:
        row = _handover_row(
            "sales-handovers", o, cache, o.sent_by_id, o.recipient_id,
            o.material, o.packs, "packs")
        row["pack_size_kg"] = num_qty(o.pack_size_kg)
        rows.append(row)
    Money = _m("commerce.MoneyHandover")
    for o in Money.objects.all().order_by("-pk")[:1000]:
        row = _handover_row(
            "money-handovers", o, cache, o.sender_id, o.recipient_id,
            None, o.amount, "naira")
        row["route"] = o.route
        row["method"] = o.method
        rows.append(row)
    Bran = _m("api_v1.BranCollection")
    for o in Bran.objects.all().order_by("-pk")[:1000]:
        row = _handover_row(
            "bran-collections", o, cache, o.recorded_by_id,
            o.confirmed_by_id, o.material, o.bags, "bags")
        row["date"] = o.created_at.date().isoformat() if o.created_at else None
        row["decided_at"] = (o.confirmed_at.isoformat()
                             if o.confirmed_at else None)
        row["customer_name"] = o.customer_name
        rows.append(row)
    Delivery = _m("finished_store.WarehouseDelivery")
    for o in Delivery.objects.all().order_by("-pk")[:1000]:
        row = _handover_row(
            "warehouse-deliveries", o, cache, o.recorded_by_id, None,
            o.material_type, o.quantity, "packs",
            reason=o.confirm_note or "")
        row["decided_at"] = (o.confirmed_at.isoformat()
                             if o.confirmed_at else None)
        row["receiver"] = {"id": None, "full_name": o.supply_to,
                           "username": ""}
        row["warehouse_id"] = o.warehouse_id
        row["state"] = getattr(o, "state", "") or ""
        row["driver_name"] = getattr(o, "driver_name", "") or ""
        rows.append(row)
    return rows


_PENDING_STATUSES = ("pending", "partial", "disputed", "review",
                     "pending_gm")


def incoming_handovers(user):
    """Pending handovers addressed to this staff member, all types."""
    rows = [r for r in _all_handover_rows()
            if r["receiver"].get("id") == user.pk
            and r["status"] in _PENDING_STATUSES]
    for r in rows:  # receiver perspective: Waiting for acknowledgement
        r["direction"] = "incoming"
        r["viewer_status"] = "waiting" if r["status"] == "pending" else r["status"]
        r["status_label"] = {"pending_md":"Waiting for MD","received":"Part received","needs_review":"Needs review","returned_confirmed":"Return confirmed"}.get(r["viewer_status"], r["viewer_status"].replace("_"," ").title())
    # Bran collections wait for the GM (no named receiver until confirm).
    try:
        from api_v1 import auth as _A
        if _A.role_of(user) == "gm":
            rows += [r for r in _all_handover_rows()
                     if r["type"] == "bran-collections"
                     and r["status"] == "pending_gm"
                     and r not in rows]
    except Exception:
        pass
    rows.sort(key=lambda r: r["created_at"] or "", reverse=True)
    return {"incoming": rows, "count": len(rows)}


def period_handovers(start=None, end=None, user=None, role=None):
    """Every handover sent, accepted or rejected in [start, end]
    (None = all time) for the existing report summary periods
    (daily/weekly/monthly/all). MD and GM see all rows; other roles
    see only rows they are a party to."""
    rows = []
    for r in _all_handover_rows():
        sent = (r["created_at"] or "")[:10] or r["date"] or ""
        decided = (r["decided_at"] or "")[:10]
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
            r["direction"] = ("outgoing" if user.pk == r["sender"].get("id")
                              else "incoming" if user.pk == r["receiver"].get("id")
                              else "oversight")
            r["viewer_status"] = (
                "waiting" if r["status"] == "pending"
                and r["direction"] == "incoming"
                else "confirm_return" if r["status"] in ("returned", "rejected")
                and r["direction"] == "outgoing" else r["status"])
            r["status_label"] = {"pending_md":"Waiting for MD","received":"Part received","needs_review":"Needs review","returned_confirmed":"Return confirmed"}.get(r["viewer_status"], r["viewer_status"].replace("_"," ").title())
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
