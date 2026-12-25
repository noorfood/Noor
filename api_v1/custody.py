"""Custody balances, milling/packaging expected-vs-actual, bran collections,
record corrections and MD read-only view-as (owner instructions 2026-12-24).

Additive only: existing 218 operations, alias paths and generic ApiRecord
payloads are untouched. New endpoints are registered in registry.py with
source="custody-batch" and dispatched here from views.handle().

Custody truth (bag_stock/commerce lane):
- Production officer: ProductionHolding (clean bags received), PowderHolding
  (milled flour kg), FinishedProductionStock (packs made, until issued to
  the finished-goods store).
- Raw store: BagPosition raw/clean/cleaning/transit + bran balance
  (BranReceipt qty - confirmed bran sales).
- Finished store: FinishedStoreStock. Sales manager: SalesManagerStock.
- Money in hand: commerce payments/receipts minus handovers sent.
Wheat and maize are always separate rows, with totals alongside.
"""
import logging
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.utils import timezone

from . import auth as A
from .models import BranCollection, Notification, RecordCorrection
from .serializers import serialize

_log = logging.getLogger(__name__)

MATERIALS = ("wheat", "maize")
EXPECTED_FLOUR_KG_PER_BAG = Decimal("83")
MILLING_LOW_RATIO = Decimal("0.90")      # below 90% of expected -> MD flag
# Owner tiers, example 8x10kg packs expected 80kg: 80-81 OK (note if over),
# 82-83 warning, above 83 critical MD alert. Ratios so it scales.
PACKAGING_OK_RATIO = Decimal("1.0125")       # 81/80
PACKAGING_WARNING_RATIO = Decimal("1.0375")  # 83/80
PACKAGING_HIGH_RATIO = PACKAGING_WARNING_RATIO
HOME_SCREEN = {"raw_store": 8, "production": 24, "finished_store": 35,
               "sales_manager": 48, "gm": 67, "md": 83}


def err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message,
                         "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}
    body.update(extra)
    return JsonResponse(body, status=status)


def _notify(event, **kw):
    """Existing notification mechanism; never fail the business action."""
    try:
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        _log.exception("notification failed: %s", event)
        return None


def dec(value, default=None):
    if value in (None, ""):
        return default
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default
    return out if out.is_finite() else default


def num(value):
    """JSON number: int when integral, else float (kg/naira at 2dp)."""
    d = dec(value, Decimal("0"))
    return int(d) if d == d.to_integral_value() else float(d)


def money_str(value):
    return format(dec(value, Decimal("0")).quantize(Decimal("0.01")), "f")


def _model(label):
    return apps.get_model(label)


def user_out(user):
    return {"id": user.pk, "full_name": getattr(user, "full_name", "") or "",
            "username": getattr(user, "username", "") or "",
            "role": A.role_of(user)}


# ---------------------------------------------------------------- bran ----
def bran_balance(material=None):
    """Bran on hand: receipts minus confirmed bran sales, per material."""
    Receipt = _model("production.BranReceipt")
    Sale = _model("production.BrandSale")
    out = {}
    for mat in MATERIALS:
        if material and mat != material:
            continue
        received = Receipt.objects.filter(material_type=mat).aggregate(
            n=Sum("qty_sacks"))["n"] or 0
        sold = Sale.objects.filter(material_type=mat).aggregate(
            n=Sum("qty_sacks"))["n"] or 0
        out[mat] = received - sold
    return out


def _bran_out(c):
    return {"id": c.pk, "material": c.material,
            "customer_name": c.customer_name,
            "customer_phone": c.customer_phone, "bags": c.bags,
            "status": c.status, "recorded_by": c.recorded_by_id,
            "confirmed_by": c.confirmed_by_id,
            "confirmed_at": c.confirmed_at.isoformat() if c.confirmed_at else None,
            "amount_paid": money_str(c.amount_paid) if c.amount_paid is not None else None,
            "payment_status": c.payment_status or None,
            "payment_method": c.payment_method or None,
            "bran_sale_id": c.bran_sale_id, "over_balance": c.over_balance,
            "note": c.note,
            "created_at": c.created_at.isoformat() if c.created_at else None}


def bran_collections(request, ep, user, role, data, pid):
    path, method = ep["path"], ep["method"]
    if path == "/api/v1/bran/collections/" and method == "POST":
        material = str(data.get("material") or data.get("material_type") or "").lower()
        name = str(data.get("customer_name") or data.get("buyer_name") or "").strip()
        phone = str(data.get("customer_phone") or data.get("phone") or "").strip()
        bags = data.get("bags", data.get("qty_sacks", data.get("qty")))
        fields = {}
        if material not in MATERIALS:
            fields["material"] = ["Choose wheat or maize."]
        if not name:
            fields["customer_name"] = ["Enter the customer's name."]
        try:
            bags = int(bags)
            if bags <= 0:
                raise ValueError
        except (TypeError, ValueError):
            fields["bags"] = ["Enter the number of bags collected."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        c = BranCollection.objects.create(
            material=material, customer_name=name, customer_phone=phone,
            bags=bags, recorded_by_id=user.pk,
            note=str(data.get("note") or "")[:500])
        _notify("bran_event", actor=user, sender=user, receiver=user,
                extra_roles=("gm",), reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix="pending_gm",
                payload={"material": material, "bags": bags})
        out = _bran_out(c)
        out["bran_balance"] = bran_balance()
        return ok(out, 201)
    if path == "/api/v1/bran/collections/" and method == "GET":
        qs = BranCollection.objects.all()
        if role == "raw_store":
            qs = qs.filter(recorded_by_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_bran_out(c) for c in qs[:200]],
                  bran_balance=bran_balance())
    if path == "/api/v1/bran/collections/{id}/confirm/" and method == "POST":
        if role != "gm":
            return err(403, "forbidden_role",
                       "Only the General Manager confirms bran collections.")
        c = BranCollection.objects.filter(pk=pid).first() if str(pid).isdigit() else None
        if c is None:
            return err(404, "not_found", "Bran collection not found.")
        amount = dec(data.get("amount_paid", data.get("amount")))
        pay_status = str(data.get("payment_status") or "").lower()
        fields = {}
        if amount is None or amount < 0:
            fields["amount_paid"] = ["Enter the amount the customer paid."]
        if pay_status not in ("partial", "full"):
            fields["payment_status"] = ["Say whether payment is partial or full."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        method_pay = str(data.get("payment_method") or "cash").lower()
        if method_pay not in ("cash", "transfer", "mixed"):
            method_pay = "cash"
        with transaction.atomic():
            c = BranCollection.objects.select_for_update().get(pk=c.pk)
            if c.status == "confirmed":
                return err(409, "already_confirmed",
                           "This bran collection is already confirmed.")
            balance_before = bran_balance(c.material)[c.material]
            over = c.bags > balance_before
            Sale = _model("production.BrandSale")
            sale = Sale.objects.create(
                date=date.today(), material_type=c.material,
                qty_sacks=c.bags, buyer_name=c.customer_name,
                price_per_sack=(amount / c.bags).quantize(Decimal("0.01")),
                payment_method=method_pay,
                amount_cash=amount if method_pay == "cash" else Decimal("0"),
                amount_transfer=amount if method_pay == "transfer" else Decimal("0"),
                recorded_by=user,
                notes=(f"Bran collection #{c.pk}; {pay_status} payment; "
                       f"phone {c.customer_phone}").strip())
            c.status = "confirmed"
            c.confirmed_by_id = user.pk
            c.confirmed_at = timezone.now()
            c.amount_paid = amount
            c.payment_status = pay_status
            c.payment_method = method_pay
            c.bran_sale_id = sale.pk
            c.over_balance = over
            c.save()
        recorder = A.user_model().objects.filter(pk=c.recorded_by_id).first()
        _notify("bran_event", actor=user, sender=recorder, receiver=recorder,
                extra_users=(recorder,) if recorder else (),
                extra_roles=("md",) if over else (),
                reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix="confirmed_over" if over else "confirmed",
                payload={"material": c.material, "bags": c.bags,
                         "over_balance": over})
        if over:
            _notify("needs_review", actor=user, sender=recorder,
                    receiver=recorder, extra_roles=("md",),
                    reference=f"api:bran_collection:{c.pk}",
                    dedupe_suffix="over_balance",
                    payload={"material": c.material, "bags": c.bags,
                             "bran_balance_before": balance_before})
        out = _bran_out(c)
        out["bran_balance"] = bran_balance()
        out["flagged_for_md"] = over
        return ok(out)
    return err(404, "not_found", "Not found.")


# -------------------------------------------------------------- custody ----
def _balance(key, label, material, unit, quantity, pack_size_kg=None):
    row = {"key": key, "label": label, "material": material, "unit": unit,
           "quantity": num(quantity)}
    if pack_size_kg is not None:
        row["pack_size_kg"] = num(pack_size_kg)
    return row


def money_in_hand(user, role):
    """Expected company money physically with this person.

    Owner 2026-12-25: commission is retained by the seller at sale, so a
    sales manager accumulates expected_company_amount per pack sold and
    sends that to the GM. Money in hand = expected accumulated - sent.
    GM: receipts from sales managers + bran cash + expected money from
    his own direct sales - sent to MD.
    """
    Sale = _model("commerce.ReportedSale")
    Handover = _model("commerce.MoneyHandover")
    Receipt = _model("commerce.MoneyHandoverReceipt")
    if role == "sales_manager":
        expected = Sale.objects.filter(recorded_by_id=user.pk).aggregate(
            n=Sum("expected_company_amount"))["n"] or Decimal("0")
        sent = Handover.objects.filter(sender_id=user.pk).exclude(
            status="review").aggregate(n=Sum("amount"))["n"] or Decimal("0")
        return expected - sent
    if role in ("gm", "md"):
        received = Receipt.objects.filter(actor_id=user.pk).aggregate(
            n=Sum("amount"))["n"] or Decimal("0")
        sent = Handover.objects.filter(sender_id=user.pk).exclude(
            status="review").aggregate(n=Sum("amount"))["n"] or Decimal("0")
        total = received - sent
        if role == "gm":
            BrandSale = _model("production.BrandSale")
            bran_cash = BrandSale.objects.filter(
                recorded_by_id=user.pk).aggregate(
                n=Sum("amount_cash"))["n"] or Decimal("0")
            Direct = _model("sales.DirectSalePayment")
            direct_expected = Direct.objects.filter(
                recorded_by_id=user.pk).exclude(status="rejected").aggregate(
                n=Sum("expected_company_amount"))["n"] or Decimal("0")
            total += bran_cash + direct_expected
        return total
    return Decimal("0")


def commission_retained_total(user, role):
    """Commission already kept by this seller at sale (not payable)."""
    if role == "sales_manager":
        Sale = _model("commerce.ReportedSale")
        return Sale.objects.filter(recorded_by_id=user.pk).aggregate(
            n=Sum("commission_amount"))["n"] or Decimal("0")
    # Owner 2026-12-25: commission is sales-manager/team only. Direct
    # sales (GM) have no commission.
    return Decimal("0")

def custody_history(target, limit=50):
    """Real records performed by/for this staff, newest first.

    Each row carries resource + record_id so the app can open the full
    receipt for that record. Short two-word titles only.
    """
    items = []

    def add(kind, label, material, qty, unit, ref, when, on=None,
            balance_key=None, direction=None, resource=None, record_id=None):
        items.append({"kind": kind, "label": label, "material": material,
                      "balance_key": balance_key, "direction": direction,
                      "quantity": num(qty), "unit": unit, "reference": ref,
                      "resource": resource, "record_id": record_id,
                      "date": (on or (when.date() if when else None)).isoformat()
                      if (on or when) else None,
                      "created_at": when.isoformat() if when else None,
                      "_sort": when})

    def mat(m):
        return (m or "").title()

    Movement = _model("bag_stock.BagMovement")
    for m in Movement.objects.filter(recorded_by_id=target.pk)[:50]:
        add("bag_movement", f"Bags {mat(m.material)}", m.material, m.bags,
            "bags", f"bag_movement:{m.pk}", m.created_at, m.occurred_on,
            balance_key=("clean_bags_in_hand" if m.to_location == "production"
                         else f"{m.to_location}_bags" if m.to_location
                         else f"{m.from_location}_bags"),
            direction="in" if m.to_location else "out",
            resource="bag-movements", record_id=m.pk)
    Event = _model("bag_stock.FinishedStockEvent")
    for e in Event.objects.filter(recorded_by_id=target.pk)[:50]:
        add("finished_event", f"Packs {mat(e.material)}", e.material, e.packs,
            "packs", f"finished_event:{e.pk}", e.created_at, e.occurred_on,
            balance_key=("finished_store_packs" if e.kind == "received"
                         else "packs_in_hand"),
            direction="out" if e.kind == "sent" else "in",
            resource="finished-events", record_id=e.pk)
    Milling = _model("bag_stock.MillingRecord")
    for r in Milling.objects.filter(officer_id=target.pk)[:50]:
        add("milling", f"Milling {mat(r.material)}", r.material, r.powder_kg,
            "kg", f"milling_record:{r.pk}", r.created_at, r.date,
            balance_key="milled_flour", direction="in",
            resource="milling-records", record_id=r.pk)
        add("milling_bags_used", f"Bags Used", r.material, r.bags, "bags",
            f"milling_record:{r.pk}", r.created_at, r.date,
            balance_key="clean_bags_in_hand", direction="out",
            resource="milling-records", record_id=r.pk)
    Packaging = _model("bag_stock.PackagingRecord")
    for r in Packaging.objects.filter(officer_id=target.pk)[:50]:
        add("packaging", f"Packaging {mat(r.material)}", r.material, r.packs,
            "packs", f"packaging_record:{r.pk}", r.created_at, r.date,
            balance_key="packs_in_hand", direction="in",
            resource="packaging-records", record_id=r.pk)
        if r.powder_used_kg:
            add("packaging_flour_used", "Flour Used", r.material,
                r.powder_used_kg, "kg", f"packaging_record:{r.pk}",
                r.created_at, r.date, balance_key="milled_flour",
                direction="out", resource="packaging-records", record_id=r.pk)
    # Handovers performed by / for this staff.
    Transfer = _model("bag_stock.ProductionTransfer")
    for h in Transfer.objects.filter(sent_by_id=target.pk)[:50]:
        add("production_handover_sent", f"Clean {mat(h.material)}", h.material,
            h.bags, "bags", f"production_handover:{h.pk}", h.created_at,
            h.date, balance_key="clean_store_bags", direction="out",
            resource="production-handovers", record_id=h.pk)
    for h in Transfer.objects.filter(recipient_id=target.pk)[:50]:
        add("production_handover_received", f"Clean {mat(h.material)}",
            h.material, h.bags, "bags", f"production_handover:{h.pk}",
            h.created_at, h.date, balance_key="clean_bags_in_hand",
            direction="in", resource="production-handovers", record_id=h.pk)
    FinishedH = _model("bag_stock.FinishedHandover")
    for h in FinishedH.objects.filter(sent_by_id=target.pk)[:50]:
        add("finished_handover_sent", f"Packs {mat(h.material)}", h.material,
            h.packs, "packs", f"finished_handover:{h.pk}", h.created_at,
            h.date, balance_key="packs_in_hand", direction="out",
            resource="finished-handovers", record_id=h.pk)
    for h in FinishedH.objects.filter(recipient_id=target.pk)[:50]:
        add("finished_handover_received", f"Packs {mat(h.material)}",
            h.material, h.packs, "packs", f"finished_handover:{h.pk}",
            h.created_at, h.date, balance_key="finished_store_packs",
            direction="in", resource="finished-handovers", record_id=h.pk)
    Goods = _model("bag_stock.SalesGoodsHandover")
    for h in Goods.objects.filter(sent_by_id=target.pk)[:50]:
        add("goods_sent", f"Packs {mat(h.material)}", h.material, h.packs,
            "packs", f"sales_handover:{h.pk}", h.created_at, h.date,
            balance_key="finished_store_packs", direction="out",
            resource="sales-handovers", record_id=h.pk)
    for h in Goods.objects.filter(recipient_id=target.pk)[:50]:
        add("goods_collected", f"Goods {mat(h.material)}", h.material,
            h.packs, "packs", f"sales_handover:{h.pk}", h.created_at, h.date,
            balance_key="packs_in_hand", direction="in",
            resource="sales-handovers", record_id=h.pk)
    BranReceipt = _model("production.BranReceipt")
    for r in BranReceipt.objects.filter(received_by_id=target.pk)[:50]:
        add("bran_receipt", f"Bran {mat(r.material_type)}", r.material_type,
            r.qty_sacks, "bags", f"bran_receipt:{r.pk}", r.created_at, r.date,
            balance_key="bran_bags", direction="in",
            resource="bran-receipts", record_id=r.pk)
    BrandSale = _model("production.BrandSale")
    for r in BrandSale.objects.filter(recorded_by_id=target.pk)[:50]:
        add("bran_sale", f"Bran {mat(r.material_type)}", r.material_type,
            r.qty_sacks, "bags", f"bran_sale:{r.pk}", r.created_at, r.date,
            balance_key="bran_bags", direction="out",
            resource="bran-sales", record_id=r.pk)
    for c in BranCollection.objects.filter(recorded_by_id=target.pk)[:50]:
        add("bran_collection", f"Bran {mat(c.material)}", c.material, c.bags,
            "bags", f"bran_collection:{c.pk}", c.created_at, None,
            balance_key="bran_bags", direction="out",
            resource="bran-collections", record_id=c.pk)
    Direct = _model("sales.DirectSalePayment")
    for s_ in Direct.objects.filter(recorded_by_id=target.pk)[:50]:
        add("direct_sale", f"Direct {mat(s_.material_type)}", s_.material_type,
            s_.qty_sold, "packs", f"direct_sale:{s_.pk}", s_.created_at,
            s_.date, balance_key="packs_in_hand", direction="out",
            resource="direct-sales", record_id=s_.pk)
        add("direct_sale_expected", "Direct Money", s_.material_type,
            s_.expected_company_amount, "naira", f"direct_sale:{s_.pk}",
            s_.created_at, s_.date, balance_key="money_in_hand",
            direction="in", resource="direct-sales", record_id=s_.pk)
    Reported = _model("commerce.ReportedSale")
    for r in Reported.objects.filter(recorded_by_id=target.pk)[:50]:
        add("sale_expected", f"Sale {mat(r.material)}", r.material,
            r.expected_company_amount, "naira", f"reported_sale:{r.pk}",
            r.created_at, r.date, balance_key="money_in_hand", direction="in",
            resource="reported-sales", record_id=r.pk)
        if r.commission_amount:
            add("commission_retained", "Commission", r.material,
                r.commission_amount, "naira", f"reported_sale:{r.pk}",
                r.created_at, r.date, balance_key="commission_retained",
                direction="in", resource="reported-sales", record_id=r.pk)
    Handover = _model("commerce.MoneyHandover")
    for h in Handover.objects.filter(sender_id=target.pk)[:50]:
        add("money_sent", "Money Sent", None, h.amount, "naira",
            f"money_handover:{h.pk}", h.created_at, h.date,
            balance_key="money_in_hand", direction="out",
            resource="money-handovers", record_id=h.pk)
    for h in Handover.objects.filter(recipient_id=target.pk)[:50]:
        add("money_received", "Money Received", None, h.amount, "naira",
            f"money_handover:{h.pk}", h.created_at, h.date,
            balance_key="money_in_hand", direction="in",
            resource="money-handovers", record_id=h.pk)
    items.sort(key=lambda x: x["_sort"] or timezone.now(), reverse=True)
    for item in items:
        item.pop("_sort", None)
    return items[:limit]


def custody_payload(target):
    role = A.role_of(target)
    balances = []
    Position = _model("bag_stock.BagPosition")
    positions = {(p.material, p.location): p.bags for p in Position.objects.all()}

    if role in ("raw_store", "md"):
        # Short two-word labels; no transit/awaiting card (owner).
        labels = {"raw_store": "Raw", "clean_store": "Clean",
                  "cleaning": "Cleaning"}
        if role == "md":
            labels["production"] = "Clean"
        for location, label in labels.items():
            for mat in MATERIALS:
                balances.append(_balance(
                    f"{location}_bags", f"{label} {mat.title()}", mat, "bags",
                    positions.get((mat, location), 0)))
    if role in ("raw_store", "gm", "md"):
        bran = bran_balance()
        for mat in MATERIALS:
            balances.append(_balance("bran_bags", f"Bran {mat.title()}",
                                     mat, "bags", bran[mat]))
    if role == "gm":
        pending = BranCollection.objects.filter(status="pending_gm")
        for mat in MATERIALS:
            balances.append(_balance(
                "bran_pending_confirmation",
                f"Bran Pending", mat, "bags",
                pending.filter(material=mat).aggregate(n=Sum("bags"))["n"] or 0))

    Holding = _model("bag_stock.ProductionHolding")
    Powder = _model("bag_stock.PowderHolding")
    FinishedProd = _model("bag_stock.FinishedProductionStock")
    if role == "production" or Holding.objects.filter(officer_id=target.pk).exists():
        held = {h.material: h.bags for h in
                Holding.objects.filter(officer_id=target.pk)}
        for mat in MATERIALS:
            balances.append(_balance(
                "clean_bags_in_hand", f"Clean {mat.title()}", mat,
                "bags", held.get(mat, 0)))
    if role == "production" or Powder.objects.filter(officer_id=target.pk).exists():
        powder = {h.material: h.kg for h in
                  Powder.objects.filter(officer_id=target.pk)}
        for mat in MATERIALS:
            kg = powder.get(mat)
            balances.append(_balance(
                "milled_flour", f"Flour {mat.title()}", mat, "kg",
                kg if kg is not None else 0))
    if role == "production" or FinishedProd.objects.filter(officer_id=target.pk).exists():
        rows = list(FinishedProd.objects.filter(officer_id=target.pk))
        seen = {(r.material, str(r.pack_size_kg)) for r in rows}
        for mat in MATERIALS:
            if (mat, "10.00") not in seen and (mat, "10") not in seen:
                balances.append(_balance(
                    "packs_in_hand", f"Packs {mat.title()}", mat,
                    "packs", 0, pack_size_kg=10))
        for r in rows:
            balances.append(_balance(
                "packs_in_hand", f"Packs {r.material.title()}",
                r.material, "packs", r.packs, pack_size_kg=r.pack_size_kg))

    if role in ("finished_store", "md"):
        Store = _model("bag_stock.FinishedStoreStock")
        rows = list(Store.objects.all())
        seen = {(r.material, str(r.pack_size_kg)) for r in rows}
        for mat in MATERIALS:
            if (mat, "10.00") not in seen and (mat, "10") not in seen:
                balances.append(_balance(
                    "finished_store_packs", f"Packs {mat.title()}", mat,
                    "packs", 0, pack_size_kg=10))
        for r in rows:
            balances.append(_balance(
                "finished_store_packs", f"Packs {r.material.title()}",
                r.material, "packs", r.packs, pack_size_kg=r.pack_size_kg))

    if role in ("sales_manager", "gm"):
        Stock = _model("bag_stock.SalesManagerStock")
        rows = list(Stock.objects.filter(officer_id=target.pk))
        seen = {(r.material, str(r.pack_size_kg)) for r in rows}
        for mat in MATERIALS:
            if (mat, "10.00") not in seen and (mat, "10") not in seen:
                balances.append(_balance(
                    "packs_in_hand",
                    f"{'Goods' if role == 'gm' else 'Packs'} {mat.title()}",
                    mat, "packs", 0, pack_size_kg=10))
        for r in rows:
            balances.append(_balance(
                "packs_in_hand",
                f"{'Goods' if role == 'gm' else 'Packs'} {r.material.title()}",
                r.material, "packs", r.packs, pack_size_kg=r.pack_size_kg))

    if role in ("sales_manager", "gm", "md"):
        balances.append(_balance(
            "money_in_hand",
            "Company Money" if role == "sales_manager" else "Cash Held",
            None, "naira", money_in_hand(target, role)))
    if role == "sales_manager":
        balances.append(_balance(
            "commission_retained", "Commission", None, "naira",
            commission_retained_total(target, role)))

    def total(unit, key=None, material=None):
        return num(sum(dec(b["quantity"], Decimal("0")) for b in balances
                       if b["unit"] == unit
                       and (key is None or b["key"] == key)
                       and (material is None or b["material"] == material)))

    totals = {
        "bags_by_material": {m: total("bags", material=m) for m in MATERIALS},
        "total_bags": total("bags"),
        "bran_bags_by_material": {m: total("bags", "bran_bags", m)
                                  for m in MATERIALS},
        "total_bran_bags": total("bags", "bran_bags"),
        "powder_kg_by_material": {m: total("kg", "milled_flour", m)
                                  for m in MATERIALS},
        "total_powder_kg": total("kg", "milled_flour"),
        "packs_by_material": {m: total("packs", material=m) for m in MATERIALS},
        "total_packs": total("packs"),
        "money_naira": money_str(money_in_hand(target, role))
        if role in ("sales_manager", "gm", "md") else "0.00",
        "expected_company_money_in_hand": money_str(
            money_in_hand(target, role))
        if role == "sales_manager" else "0.00",
        "commission_retained_naira": money_str(
            commission_retained_total(target, role)),
    }
    return {"user": user_out(target), "role": role,
            "home_screen_id": HOME_SCREEN.get(role),
            "balances": balances, "totals": totals,
            "history": custody_history(target)}


def _audit(actor, target, action):
    try:
        AuditLog = _model("audit.AuditLog")
        AuditLog.objects.create(
            user_id=actor.pk, user_name=getattr(actor, "full_name", "") or "",
            user_role=A.role_of(actor) or "", module="api_v1", action=action,
            object_type="accounts.User", object_id=str(target.pk),
            description=(f"MD viewed {target.full_name} "
                         f"({A.role_of(target)}) read-only (view-as)."))
    except Exception:
        _log.exception("view-as audit failed")


def custody_view(request, ep, user, role, data, pid):
    path = ep["path"]
    if path == "/api/v1/custody/me/":
        return ok(custody_payload(user))
    # MD-only below: explicit check because dispatch allows GM oversight GETs.
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the MD can view another staff member's account.")
    target = A.user_model().objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if target is None:
        return err(404, "not_found", "Staff member not found.")
    payload = custody_payload(target)
    _audit(user, target, "view_as" if "view-as" in path else "custody_view")
    if "view-as" in path:
        payload.update({
            "view_as": True, "read_only": True,
            "notifications_unread": Notification.objects.filter(
                user_id=target.pk, is_read=False).count(),
            "recent_activity": payload["history"],
        })
    return ok(payload)


# ------------------------------------------------- milling / packaging ----
def _production_defaults(data):
    material = str(data.get("material") or data.get("material_type") or "").lower()
    shift = str(data.get("shift") or "morning").lower()
    on = data.get("date") or date.today().isoformat()
    return material, shift, on


def milling_create(user, role, data):
    material, shift, on = _production_defaults(data)
    bags_raw = data.get("bags_used", data.get("bags"))
    powder = dec(data.get("powder_kg", data.get(
        "flour_kg", data.get("flour_produced_kg", data.get("produced_kg")))))
    fields = {}
    if material not in MATERIALS:
        fields["material"] = ["Choose wheat or maize."]
    if shift not in ("morning", "afternoon", "night"):
        fields["shift"] = ["Choose morning, afternoon or night."]
    try:
        bags = int(bags_raw)
        if bags <= 0 or str(bags) != str(bags_raw).strip():
            raise ValueError
    except (TypeError, ValueError):
        fields["bags_used"] = ["Enter the number of bags used."]
        bags = 0
    if powder is None or powder <= 0:
        fields["powder_kg"] = ["Enter the total flour produced (kg)."]
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)

    expected = EXPECTED_FLOUR_KG_PER_BAG * bags
    expected_packs = int(powder // 10)
    remainder = powder - (10 * expected_packs)
    low = powder < expected * MILLING_LOW_RATIO
    Holding = _model("bag_stock.ProductionHolding")
    Powder = _model("bag_stock.PowderHolding")
    Milling = _model("bag_stock.MillingRecord")
    Position = _model("bag_stock.BagPosition")
    Movement = _model("bag_stock.BagMovement")
    with transaction.atomic():
        holding, _ = Holding.objects.get_or_create(
            officer=user, material=material)
        shortfall = bags > holding.bags
        record = Milling.objects.create(
            date=on, material=material, shift=shift, bags=bags,
            input_weight_kg=dec(data.get("input_weight_kg")),
            powder_kg=powder,
            powder_bags=data.get("powder_bags") or None,
            machine=str(data.get("machine") or "")[:100],
            note=str(data.get("note") or "")[:500], officer=user,
            review_status="needs_review" if (low or shortfall) else "pending",
            review_note=("Flour far below expected (83 kg/bag)."
                         if low else
                         "Bags used exceed clean bags in hand."
                         if shortfall else ""))
        holding.bags = max(0, holding.bags - bags)
        holding.save(update_fields=["bags"])
        position, _ = Position.objects.get_or_create(
            material=material, location="production")
        moved = min(bags, position.bags)
        if moved:
            position.bags -= moved
            position.save(update_fields=["bags"])
            Movement.objects.create(
                material=material, from_location="production",
                to_location="", bags=moved, occurred_on=on,
                recorded_by=user, kind="milling_input", milling=record)
        stock, _ = Powder.objects.get_or_create(officer=user, material=material)
        stock.kg = (stock.kg or Decimal("0")) + powder
        stock.save(update_fields=["kg"])
    _notify("production_recorded", actor=user, sender=user, receiver=user,
            extra_roles=("gm",), reference=f"bag_stock:milling_record:{record.pk}",
            dedupe_suffix="recorded",
            payload={"material": material, "bags": bags, "shift": shift})
    if low or shortfall:
        _notify("needs_review", actor=user, sender=user, receiver=user,
                extra_roles=("md",),
                reference=f"bag_stock:milling_record:{record.pk}",
                dedupe_suffix="low_flour" if low else "custody_shortfall",
                payload={"material": material, "bags_used": bags,
                         "powder_kg": str(powder),
                         "expected_flour_kg": str(expected)})
    out = serialize(record, role)
    out.update({
        "bags_used": bags,
        "expected_flour_kg": num(expected),
        "expected_10kg_packs": expected_packs,
        "expected_packs_kg": expected_packs * 10,
        "remainder_kg": num(remainder),
        "flagged_for_md": bool(low or shortfall),
        "clean_bags_balance": holding.bags,
        "milled_flour_balance_kg": num(stock.kg),
    })
    return ok(out, 201)


def packaging_create(user, role, data):
    material, shift, on = _production_defaults(data)
    size = dec(data.get("pack_size_kg", data.get("pack_size")), Decimal("10"))
    used = dec(data.get("powder_used_kg", data.get(
        "flour_used_kg", data.get("actual_flour_kg", data.get("powder_used")))))
    note = str(data.get("note") or data.get("reason") or
               data.get("explanation") or "").strip()
    fields = {}
    if material not in MATERIALS:
        fields["material"] = ["Choose wheat or maize."]
    if shift not in ("morning", "afternoon", "night"):
        fields["shift"] = ["Choose morning, afternoon or night."]
    try:
        packs = int(data.get("packs"))
        if packs <= 0:
            raise ValueError
    except (TypeError, ValueError):
        fields["packs"] = ["Enter the number of packs made."]
        packs = 0
    if size is None or size <= 0:
        fields["pack_size_kg"] = ["Enter the pack size."]
        size = Decimal("10")
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)
    expected = size * packs
    if used is None:
        used = expected  # legacy payloads without actual flour
    if used <= 0:
        return err(422, "validation_failed", "Check the fields.",
                   {"powder_used_kg": ["Enter the flour actually used (kg)."]})
    if used > expected and not note:
        return err(422, "note_required",
                   "Flour used is above expected. Write a note explaining "
                   "it to the MD.",
                   {"note": ["Explain the extra flour used."]})
    if used <= expected * PACKAGING_OK_RATIO:
        flag_level = "ok"
    elif used <= expected * PACKAGING_WARNING_RATIO:
        flag_level = "warning"
    else:
        flag_level = "critical"
    high = flag_level == "critical"
    Powder = _model("bag_stock.PowderHolding")
    Packaging = _model("bag_stock.PackagingRecord")
    FinishedProd = _model("bag_stock.FinishedProductionStock")
    Event = _model("bag_stock.FinishedStockEvent")
    with transaction.atomic():
        stock, _ = Powder.objects.get_or_create(officer=user, material=material)
        shortfall = stock.kg is not None and used > stock.kg
        record = Packaging.objects.create(
            date=on, material=material, shift=shift, powder_used_kg=used,
            powder_used_bags=data.get("powder_used_bags") or None,
            packs=packs, pack_size_kg=size, officer=user,
            review_status="needs_review" if (flag_level != "ok" or shortfall) else "pending",
            note=note[:500],
            review_note=(f"[{flag_level}] " + note)[:300])
        stock.kg = max(Decimal("0"), (stock.kg or Decimal("0")) - used)
        stock.save(update_fields=["kg"])
        finished, _ = FinishedProd.objects.get_or_create(
            officer=user, material=material, pack_size_kg=size)
        finished.packs += packs
        finished.save(update_fields=["packs"])
        Event.objects.create(material=material, pack_size_kg=size,
                             packs=packs, kind="packaged", recorded_by=user,
                             occurred_on=on, packaging=record)
    _notify("finished_recorded", actor=user, sender=user, receiver=user,
            extra_roles=("gm",),
            reference=f"bag_stock:packaging_record:{record.pk}",
            dedupe_suffix="recorded",
            payload={"material": material, "packs": packs,
                     "pack_size_kg": str(size)})
    if flag_level == "warning" and not shortfall:
        _notify("needs_review", actor=user, sender=user, receiver=user,
                extra_roles=("gm",),
                reference=f"bag_stock:packaging_record:{record.pk}",
                dedupe_suffix="flour_warning",
                payload={"material": material, "packs": packs,
                         "powder_used_kg": str(used),
                         "expected_flour_kg": str(expected),
                         "flag_level": "warning", "note": note})
    if high or shortfall:
        _notify("needs_review", actor=user, sender=user, receiver=user,
                extra_roles=("md",),
                reference=f"bag_stock:packaging_record:{record.pk}",
                dedupe_suffix="high_flour" if high else "custody_shortfall",
                payload={"material": material, "packs": packs,
                         "powder_used_kg": str(used),
                         "expected_flour_kg": str(expected), "note": note})
    out = serialize(record, role)
    out.update({
        "expected_flour_kg": num(expected),
        "actual_flour_kg": num(used),
        "excess_kg": num(max(Decimal("0"), used - expected)),
        "flag_level": flag_level,
        "flagged_for_md": bool(high or shortfall),
        "milled_flour_balance_kg": num(stock.kg),
        "packs_in_hand": finished.packs,
    })
    return ok(out, 201)


# ------------------------------------------- custody hooks for API lane ----
def credit_production_holding(transfer):
    """API accept of a production handover credits the officer's inventory."""
    try:
        with transaction.atomic():
            Holding = _model("bag_stock.ProductionHolding")
            holding, _ = Holding.objects.get_or_create(
                officer_id=transfer.recipient_id, material=transfer.material)
            holding.bags += transfer.bags
            holding.save(update_fields=["bags"])
            Position = _model("bag_stock.BagPosition")
            transit, _ = Position.objects.get_or_create(
                material=transfer.material, location="transit")
            moved = min(transfer.bags, transit.bags)
            if moved:
                transit.bags -= moved
                transit.save(update_fields=["bags"])
                prod, _ = Position.objects.get_or_create(
                    material=transfer.material, location="production")
                prod.bags += moved
                prod.save(update_fields=["bags"])
    except Exception:
        _log.exception("production holding credit failed")


def debit_finished_production(handover):
    try:
        Stock = _model("bag_stock.FinishedProductionStock")
        stock = Stock.objects.filter(
            officer_id=handover.sent_by_id, material=handover.material,
            pack_size_kg=handover.pack_size_kg).first()
        if stock:
            stock.packs = max(0, stock.packs - handover.packs)
            stock.save(update_fields=["packs"])
    except Exception:
        _log.exception("finished production debit failed")


def credit_finished_store(handover, packs):
    try:
        Stock = _model("bag_stock.FinishedStoreStock")
        stock, _ = Stock.objects.get_or_create(
            material=handover.material, pack_size_kg=handover.pack_size_kg)
        stock.packs += int(packs)
        stock.save(update_fields=["packs"])
    except Exception:
        _log.exception("finished store credit failed")


def debit_finished_store(handover):
    try:
        Stock = _model("bag_stock.FinishedStoreStock")
        stock = Stock.objects.filter(
            material=handover.material,
            pack_size_kg=handover.pack_size_kg).first()
        if stock:
            stock.packs = max(0, stock.packs - handover.packs)
            stock.save(update_fields=["packs"])
    except Exception:
        _log.exception("finished store debit failed")


def credit_sales_stock(handover):
    try:
        Stock = _model("bag_stock.SalesManagerStock")
        stock, _ = Stock.objects.get_or_create(
            officer_id=handover.recipient_id, material=handover.material,
            pack_size_kg=handover.pack_size_kg)
        stock.packs += handover.packs
        stock.save(update_fields=["packs"])
    except Exception:
        _log.exception("sales stock credit failed")


def debit_direct_sale_goods(sale):
    """GM direct sale: goods leave the GM's in-hand balance."""
    try:
        Stock = _model("bag_stock.SalesManagerStock")
        size = Decimal(str(getattr(sale, "product_size", "10kg")).replace("kg", "") or "10")
        stock = Stock.objects.filter(
            officer_id=sale.recorded_by_id, material=sale.material_type,
            pack_size_kg=size).first()
        if stock:
            stock.packs = max(0, stock.packs - int(sale.qty_sold))
            stock.save(update_fields=["packs"])
    except Exception:
        _log.exception("direct sale goods debit failed")


# ----------------------------------------------------------- corrections ----
# Whitelisted editable fields only. Status, decision, confirmation and
# money-amount fields are never editable through a correction.
CORRECTION_WHITELIST = {
    "milling-records": ("bag_stock.MillingRecord",
        ("date", "material", "shift", "bags", "powder_kg", "powder_bags",
         "input_weight_kg", "machine")),
    "packaging-records": ("bag_stock.PackagingRecord",
        ("date", "material", "shift", "packs", "pack_size_kg",
         "powder_used_kg", "powder_used_bags")),
    "cleaning-jobs": ("bag_stock.CleaningJob",
        ("date", "material", "cleaner", "issued_bags", "weight_kg")),
    "production-handovers": ("bag_stock.ProductionTransfer",
        ("date", "material", "bags", "weight_kg")),
    "finished-handovers": ("bag_stock.FinishedHandover",
        ("date", "material", "packs", "pack_size_kg")),
    "sales-handovers": ("bag_stock.SalesGoodsHandover",
        ("date", "material", "packs", "pack_size_kg")),
    "expenses": ("pricing.OperationalExpense",
        ("date", "description", "notes")),
    "reported-sales": ("commerce.ReportedSale",
        ("date", "material", "packs", "pack_size_kg", "buyer", "notes")),
    "money-handovers": ("commerce.MoneyHandover",
        ("date", "reference", "note", "method")),
    "bran-collections": (None,
        ("material", "customer_name", "customer_phone", "bags", "note")),
}


def _correction_target(c):
    label, _fields = CORRECTION_WHITELIST[c.resource]
    if label is None:
        return BranCollection.objects.filter(pk=c.record_id).first()
    return _model(label).objects.filter(pk=c.record_id).first()


def _correction_out(c, role):
    out = {"id": c.pk, "requested_by": c.requested_by_id,
           "resource": c.resource, "record_id": c.record_id,
           "requested_change": c.requested_change, "reason": c.reason,
           "status": c.status, "edited": c.status == "applied",
           "old_values": c.old_values, "new_values": c.new_values,
           "decided_by": c.decided_by_id,
           "decided_at": c.decided_at.isoformat() if c.decided_at else None,
           "decision_note": c.decision_note,
           "applied_by": c.applied_by_id,
           "applied_at": c.applied_at.isoformat() if c.applied_at else None,
           "created_at": c.created_at.isoformat() if c.created_at else None}
    target = _correction_target(c)
    if target is not None:
        try:
            out["record"] = serialize(target, role)
        except Exception:
            out["record"] = {"id": c.record_id}
    return out


def corrections(request, ep, user, role, data, pid):
    path, method = ep["path"], ep["method"]
    if path == "/api/v1/record-corrections/" and method == "POST":
        resource = str(data.get("resource") or "").strip()
        record_id = data.get("record_id", data.get("id"))
        change = str(data.get("requested_change") or data.get("change") or
                     data.get("description") or "").strip()
        fields = {}
        if resource not in CORRECTION_WHITELIST:
            fields["resource"] = ["This record type cannot be corrected here."]
        if not str(record_id or "").isdigit():
            fields["record_id"] = ["Say which record to correct."]
        if not change:
            fields["requested_change"] = ["Write what you want to change."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        probe = RecordCorrection(resource=resource, record_id=int(record_id))
        if _correction_target(probe) is None:
            return err(404, "not_found", "Record not found.")
        c = RecordCorrection.objects.create(
            requested_by_id=user.pk, resource=resource,
            record_id=int(record_id), requested_change=change,
            reason=str(data.get("reason") or ""))
        _notify("correction_requested", actor=user, sender=user, receiver=user,
                extra_roles=("md",), reference=f"api:record_correction:{c.pk}",
                dedupe_suffix="requested",
                payload={"resource": resource, "record_id": c.record_id})
        return ok(_correction_out(c, role), 201)
    if path == "/api/v1/record-corrections/" and method == "GET":
        qs = RecordCorrection.objects.all()
        if role != "md":
            qs = qs.filter(requested_by_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_correction_out(c, role) for c in qs[:200]])
    c = RecordCorrection.objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if c is None:
        return err(404, "not_found", "Correction request not found.")
    if path == "/api/v1/record-corrections/{id}/" and method == "GET":
        if role != "md" and c.requested_by_id != user.pk:
            return err(403, "forbidden_role", "This request is not yours.")
        return ok(_correction_out(c, role))
    if path == "/api/v1/record-corrections/{id}/decision/" and method == "POST":
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD decides correction requests.")
        decision = str(data.get("decision") or "").lower()
        if decision not in ("approve", "approved", "reject", "rejected"):
            return err(422, "validation_failed",
                       "decision must be approve or reject.",
                       {"decision": ["Use approve or reject."]})
        if c.status != "pending":
            return err(409, "invalid_transition",
                       f"Request is already {c.status}.")
        c.status = "approved" if decision.startswith("approve") else "rejected"
        c.decided_by_id = user.pk
        c.decided_at = timezone.now()
        c.decision_note = str(data.get("note") or "")[:500]
        c.save()
        requester = A.user_model().objects.filter(pk=c.requested_by_id).first()
        _notify("correction_decided", actor=user, sender=requester,
                receiver=requester,
                extra_users=(requester,) if requester else (),
                reference=f"api:record_correction:{c.pk}",
                dedupe_suffix=c.status,
                payload={"resource": c.resource, "decision": c.status})
        return ok(_correction_out(c, role))
    if path == "/api/v1/record-corrections/{id}/apply/" and method == "PATCH":
        if role != "md" and c.requested_by_id != user.pk:
            return err(403, "forbidden_role",
                       "Only the requester or the MD can apply this correction.")
        if c.status != "approved":
            return err(409, "invalid_transition",
                       "Correction must be approved by the MD first.")
        fields_in = data.get("fields") if isinstance(data.get("fields"), dict) \
            else {k: v for k, v in data.items() if k != "fields"}
        _label, allowed = CORRECTION_WHITELIST[c.resource]
        bad = [k for k in fields_in if k not in allowed]
        if bad or not fields_in:
            return err(422, "validation_failed",
                       "Only these fields can be corrected: "
                       + ", ".join(allowed) + ".",
                       {k: ["Not editable."] for k in bad} or
                       {"fields": ["Say what to change."]})
        target = _correction_target(c)
        if target is None:
            return err(404, "not_found", "Record not found.")
        if c.resource == "bran-collections" and target.status == "confirmed":
            return err(409, "invalid_transition",
                       "A confirmed bran collection cannot be edited.")
        old = {k: (str(getattr(target, k)) if getattr(target, k) is not None
                   else None) for k in fields_in}
        for k, v in fields_in.items():
            setattr(target, k, v)
        try:
            target.full_clean(exclude=[f.name for f in
                                       target._meta.concrete_fields
                                       if f.auto_created])
        except ValidationError as e:
            return err(422, "validation_failed", "Check the fields.",
                       dict(getattr(e, "message_dict", {}) or
                            {"detail": e.messages}))
        # Queryset update: several lane models guard save() against edits;
        # an MD-approved correction is the sanctioned edit path.
        type(target).objects.filter(pk=target.pk).update(**fields_in)
        c.old_values = old
        c.new_values = {k: str(v) for k, v in fields_in.items()}
        c.status = "applied"
        c.applied_by_id = user.pk
        c.applied_at = timezone.now()
        c.save()
        return ok(_correction_out(c, role))
    return err(404, "not_found", "Not found.")



# ------------------------------------------- retained commission/targets ----
def commission_current(request, ep, user, role, data, pid):
    from pricing.retained import current_rates
    return ok({"rates": current_rates(),
               "commission_model": "retained_at_sale",
               "note": ("Seller keeps this percentage of each pack price "
                        "at sale; expected company money is the rest.")})


def commission_config_create(request, ep, user, role, data, pid):
    """MD sets commission % per pack (per material/size, effective-dated).
    Always a new version row so history and other materials survive."""
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the MD sets the commission percentage.")
    pct = dec(data.get("commission_pct", data.get("pct",
                                                 data.get("percentage"))))
    material = str(data.get("material") or data.get("material_type")
                   or "").strip().lower()
    size = str(data.get("product_size") or "10kg").strip().lower()
    fields = {}
    if pct is None or pct < 0 or pct > 100:
        fields["commission_pct"] = ["Enter a percentage from 0 to 100."]
    if material not in MATERIALS:
        fields["material_type"] = ["Choose wheat or maize."]
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)
    effective = data.get("effective_from") or date.today().isoformat()
    Config = _model("pricing.CommissionConfig")
    cfg = Config.objects.create(
        channel="sales_team", material_type=material, product_size=size,
        commission_pct=pct, effective_from=effective, created_by_id=user.pk,
        notes=str(data.get("notes") or "")[:500])
    _notify("config_changed", actor=user, sender=user, receiver=user,
            extra_users=(user,), extra_roles=("md",),
            reference=f"pricing:commission_config:{cfg.pk}",
            dedupe_suffix=f"set:{timezone.now().isoformat()}",
            payload={"kind": "commission", "material": material,
                     "product_size": size})
    out = serialize(cfg, role)
    out["commission_model"] = "retained_at_sale"
    return ok(out, 201)


def target_rewards(request, ep, user, role, data, pid):
    from .target_rewards import target_out
    Target = _model("pricing.SalesTarget")
    qs = Target.objects.all().order_by("-id")
    if role == "sales_manager":
        qs = qs.filter(sales_manager_id=user.pk)
    elif role != "md":
        return err(403, "forbidden_role",
                   "Target rewards are for the MD and the sales manager.")
    return ok([target_out(t, role) for t in qs[:200]])


def target_reward_pay(request, ep, user, role, data, pid):
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the MD pays a target reward.")
    from .target_rewards import target_out, target_progress
    Target = _model("pricing.SalesTarget")
    target = Target.objects.filter(pk=pid).first()         if str(pid).isdigit() else None
    if target is None:
        return err(404, "not_found", "Target not found.")
    if target.reward_status == "paid":
        return err(409, "invalid_transition", "This reward is already paid.",
                   {"current_status": ["paid"]})
    if dec(target.reward_amount, Decimal("0")) <= 0:
        return err(422, "validation_failed",
                   "No reward amount is set on this target.",
                   {"reward_amount": ["Set a reward amount first."]})
    if not target_progress(target)["target_hit"]:
        return err(422, "target_not_reached",
                   "The target has not been hit in its period yet.",
                   {"target": ["Not reached yet."]})
    target.reward_status = "paid"
    target.reward_paid_by_id = user.pk
    target.reward_paid_at = timezone.now()
    if not target.target_hit_at:
        target.target_hit_at = target.reward_paid_at
    target.reward_note = str(data.get("note") or "")[:300]
    target.save(update_fields=["reward_status", "reward_paid_by",
                               "reward_paid_at", "target_hit_at",
                               "reward_note"])
    seller = A.user_model().objects.filter(
        pk=target.sales_manager_id).first()
    _notify("target_reward_paid", actor=user, sender=user, receiver=seller,
            extra_users=(seller,) if seller else (), extra_roles=("md",),
            reference=f"pricing:sales_target:{target.pk}",
            dedupe_suffix="reward_paid",
            payload={"target_id": target.pk})
    return ok(target_out(target, role))


def handle_custody(request, ep, user, role, params, data):
    path = ep["path"]
    if path.startswith("/api/v1/custody/") or path.endswith("/view-as/"):
        return custody_view(request, ep, user, role, data, params.get("id"))
    if path.startswith("/api/v1/bran/collections"):
        return bran_collections(request, ep, user, role, data, params.get("id"))
    if path.startswith("/api/v1/record-corrections"):
        return corrections(request, ep, user, role, data, params.get("id"))
    if path == "/api/v1/commissions/current/":
        return commission_current(request, ep, user, role, data, params.get("id"))
    if path == "/api/v1/commissions/" and ep["method"] == "POST":
        return commission_config_create(request, ep, user, role, data, params.get("id"))
    if path == "/api/v1/targets/rewards/":
        return target_rewards(request, ep, user, role, data, params.get("id"))
    if path == "/api/v1/targets/{id}/reward-pay/":
        return target_reward_pay(request, ep, user, role, data, params.get("id"))
    return err(404, "not_found", "Not found.")
