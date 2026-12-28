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
# Owner milling tiers 2026-12-25, example 10 bags expected 830kg:
# >=820 ok, >815 and <820 warning, <=815 critical (MD alert). Above
# expected is ok. Ratios so it scales per bag count.
MILLING_OK_RATIO = Decimal(820) / Decimal(830)
MILLING_WARNING_RATIO = Decimal(815) / Decimal(830)
MILLING_LOW_RATIO = MILLING_WARNING_RATIO  # legacy alias: critical floor
# Superseded packaging tiers (flour now locked packs x size); kept only
# as legacy imports for old tests, never used to flag packaging.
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
        from .models import OpeningBalance
        opening = OpeningBalance.objects.filter(
            balance_type="bran_bags", material=mat).aggregate(
            n=Sum("delta"))["n"] or 0
        out[mat] = received - sold + opening
    return out


def _bran_out(c, user=None, role=None):
    from .serializers import plain_label
    uid = getattr(user, "pk", user)
    if c.status == "pending_gm":
        waiting = role == "gm" and uid != c.recorded_by_id
        viewer = "waiting" if waiting else "pending"
        label = "Waiting" if waiting else "Pending"
        direction = "incoming" if waiting else (
            "outgoing" if uid == c.recorded_by_id else "oversight")
    else:
        viewer = c.status
        label = plain_label(c.status)
        direction = "outgoing" if uid == c.recorded_by_id else "oversight"
    return {"id": c.pk, "material": c.material,
            "material_label": plain_label(c.material),
            "customer_name": c.customer_name,
            "customer_phone": c.customer_phone, "bags": c.bags,
            "status": c.status, "viewer_status": viewer,
            "status_label": label, "direction": direction,
            "recorded_by": c.recorded_by_id,
            "confirmed_by": c.confirmed_by_id,
            "confirmed_at": c.confirmed_at.isoformat() if c.confirmed_at else None,
            "amount_paid": money_str(c.amount_paid) if c.amount_paid is not None else None,
            "payment_status": c.payment_status or None,
            "payment_status_label": (plain_label(c.payment_status)
                                     if c.payment_status else None),
            "payment_method": c.payment_method or None,
            "payment_method_label": (plain_label(c.payment_method)
                                     if c.payment_method else None),
            "bran_sale_id": c.bran_sale_id, "over_balance": c.over_balance,
            "rejection_reason": c.rejection_reason,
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
        from .stage2 import bran_available, insufficient
        from . import enforcement as _E
        try:
            if bags > bran_available(material):
                raise insufficient(bran_available(material), bags,
                                   f"bran {material} bags")
        except _E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        c = BranCollection.objects.create(
            material=material, customer_name=name, customer_phone=phone,
            bags=bags, recorded_by_id=user.pk,
            note=str(data.get("note") or "")[:500])
        _notify("bran_confirm_needed", actor=user, sender=user, receiver=None,
                reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix="pending_gm",
                payload={"resource": "bran-collections", "record_id": c.pk, "material": material, "bags": bags})
        out = _bran_out(c, user, role)
        out["bran_balance"] = bran_balance()
        return ok(out, 201)
    # Pass-3 alias bran-collections/ = canonical bran/collections/ list.
    if path in ("/api/v1/bran/collections/",
                "/api/v1/bran-collections/") and method == "GET":
        qs = BranCollection.objects.all()
        if role == "raw_store":
            qs = qs.filter(recorded_by_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_bran_out(c, user, role) for c in qs[:200]],
                  bran_balance=bran_balance())
    if path in ("/api/v1/bran/collections/{id}/",
                "/api/v1/bran-collections/{id}/") and method == "GET":
        c = BranCollection.objects.filter(pk=pid).first() if str(pid).isdigit() else None
        if c is None:
            return err(404, "not_found", "Bran collection not found.")
        if role == "raw_store" and c.recorded_by_id != user.pk:
            return err(403, "forbidden_role", "This record is not yours.")
        out = _bran_out(c, user, role); out["bran_balance"] = bran_balance()
        return ok(out)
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
        method_pay = str(data.get("payment_method")
                         or data.get("method") or "").lower()
        if method_pay not in ("cash", "transfer", "mixed"):
            fields["payment_method"] = ["Choose cash or transfer."]
        cash_amt = dec(data.get("amount_cash"))
        transfer_amt = dec(data.get("amount_transfer"))
        if method_pay == "mixed" and (
                cash_amt is None or transfer_amt is None
                or amount is None or cash_amt + transfer_amt != amount):
            fields["payment_method"] = [
                "Enter the cash and transfer amounts, or choose one."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        with transaction.atomic():
            c = BranCollection.objects.select_for_update().get(pk=c.pk)
            if c.status == "confirmed":
                return err(409, "already_confirmed",
                           "This bran collection is already confirmed.")
            balance_before = bran_balance(c.material)[c.material]
            over = c.bags > balance_before
            if over:
                from .stage2 import insufficient
                _e = insufficient(balance_before, c.bags,
                                  f"bran {c.material} bags")
                return err(_e.status, _e.code, _e.message, _e.fields)
            Sale = _model("production.BrandSale")
            sale = Sale.objects.create(
                date=date.today(), material_type=c.material,
                qty_sacks=c.bags, buyer_name=c.customer_name,
                price_per_sack=(amount / c.bags).quantize(Decimal("0.01")),
                payment_method=method_pay,
                amount_cash=(amount if method_pay == "cash"
                             else cash_amt if method_pay == "mixed"
                             else Decimal("0")),
                amount_transfer=(amount if method_pay == "transfer"
                                 else transfer_amt if method_pay == "mixed"
                                 else Decimal("0")),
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
        _notify("bran_decided", actor=user, sender=recorder, receiver=recorder,
                extra_users=(recorder,) if recorder else (),
                
                reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix="confirmed_over" if over else "confirmed",
                payload={"resource": "bran-collections", "record_id": c.pk, "material": c.material, "bags": c.bags,
                         "over_balance": over})
        if over:
            _notify("needs_review", actor=user, sender=recorder,
                    receiver=recorder, extra_roles=("md",),
                    reference=f"api:bran_collection:{c.pk}",
                    dedupe_suffix="over_balance",
                    payload={"resource": "bran-collections", "record_id": c.pk, "material": c.material, "bags": c.bags,
                             "bran_balance_before": balance_before})
        out = _bran_out(c, user, role)
        out["bran_balance"] = bran_balance()
        out["flagged_for_md"] = over
        return ok(out)
    if path == "/api/v1/bran/collections/{id}/reject/" and method == "POST":
        # Owner 2026-12-26: receiver may reject with a reason; the bran
        # stays in the store balance (no sale is recorded) and the
        # recorder is notified.
        if role != "gm":
            return err(403, "forbidden_role",
                       "Only the General Manager rejects bran collections.")
        c = BranCollection.objects.filter(pk=pid).first() if str(pid).isdigit() else None
        if c is None:
            return err(404, "not_found", "Bran collection not found.")
        reason = str(data.get("reason") or data.get("note") or "").strip()
        if not reason:
            return err(422, "reason_required",
                       "Write the reason for rejecting.",
                       {"reason": ["Reason is required."]})
        with transaction.atomic():
            c = BranCollection.objects.select_for_update().get(pk=c.pk)
            if c.status != "pending_gm":
                return err(409, "invalid_transition",
                           f"This bran collection is already {c.status}.")
            c.status = "rejected"
            c.rejection_reason = reason[:500]
            c.confirmed_by_id = user.pk
            c.confirmed_at = timezone.now()
            c.save(update_fields=["status", "rejection_reason",
                                  "confirmed_by_id", "confirmed_at",
                                  "updated_at"])
        recorder = A.user_model().objects.filter(pk=c.recorded_by_id).first()
        _notify("bran_decided", actor=user, sender=recorder, receiver=recorder,
                extra_users=(recorder,) if recorder else (),
                reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix="rejected",
                payload={"resource": "bran-collections", "record_id": c.pk, "material": c.material, "bags": c.bags,
                         "reason": c.rejection_reason})
        out = _bran_out(c, user, role)
        out["bran_balance"] = bran_balance()
        return ok(out)
    return err(404, "not_found", "Not found.")


# -------------------------------------------------------------- custody ----
def _balance(key, label, material, unit, quantity, pack_size_kg=None):
    row = {"key": key, "label": label, "material": material, "unit": unit,
           "unit_label": "₦" if unit == "naira" else unit,
           "material_label": material.title() if material else None,
           "quantity": num(quantity),
           # Stage 4: unambiguous per-material key (key+material was fragile).
           "unique_key": key if not material or key.endswith(f"_{material}")
           else f"{key}_{material}"}
    if pack_size_kg is not None:
        row["pack_size_kg"] = num(pack_size_kg)
    return row


def money_in_hand(user, role):
    """Expected company money physically with this person.

    Owner 2026-12-25: commission is retained by the seller at sale, so a
    sales manager accumulates expected_company_amount per pack sold and
    sends that to the GM.
    Owner 2026-12-26: sending only queues a handover — money remains in
    the sender's custody until the receiver accepts it (records a
    receipt). So the sender is deducted only by receipts recorded
    against their handovers, never by a pending send; a rejected/
    returned handover leaves the money with the sender.
    GM: receipts from sales managers + bran cash + expected money from
    his own direct sales - money the MD has accepted from him.
    """
    Sale = _model("commerce.ReportedSale")
    Receipt = _model("commerce.MoneyHandoverReceipt")

    def accepted_from(sender_id):
        return Receipt.objects.filter(
            handover__sender_id=sender_id).aggregate(
            n=Sum("amount"))["n"] or Decimal("0")

    from .models import OpeningBalance
    opening_money = OpeningBalance.objects.filter(
        staff_id=user.pk, balance_type="money").aggregate(
        n=Sum("delta"))["n"] or Decimal("0")
    if role == "sales_manager":
        expected = Sale.objects.filter(recorded_by_id=user.pk).aggregate(
            n=Sum("expected_company_amount"))["n"] or Decimal("0")
        # Team sales accumulate the same way (owner 2026-12-27): the
        # company due after commission is the SM's sales balance.
        from .team_sales import team_expected_total
        expected = dec(expected) + dec(team_expected_total(user.pk))
        return expected - accepted_from(user.pk) + opening_money
    if role in ("gm", "md"):
        received = Receipt.objects.filter(actor_id=user.pk).aggregate(
            n=Sum("amount"))["n"] or Decimal("0")
        total = received - accepted_from(user.pk)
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
        return total + opening_money
    return Decimal("0")


def commission_retained_total(user, role):
    """Commission already kept by this seller at sale (not payable)."""
    if role == "sales_manager":
        Sale = _model("commerce.ReportedSale")
        own = Sale.objects.filter(recorded_by_id=user.pk).aggregate(
            n=Sum("commission_amount"))["n"] or Decimal("0")
        from .team_sales import team_commission_total
        return dec(own) + dec(team_commission_total(user.pk))
    # Owner 2026-12-25: commission is sales-manager/team only. Direct
    # sales (GM) have no commission.
    return Decimal("0")


# ------------------------------------------- MD / GM money dashboards ----
# Owner 2026-12-25: MD dashboard is money only (direct sales, manager
# sales, total sold, expected money from goods given out of the stores,
# per wheat/maize). GM dashboard is only his direct-sales money, manager
# money sent to him awaiting send to MD, and goods packs in hand.
def _agg(qs, field):
    return qs.aggregate(n=Sum(field))["n"] or Decimal("0")


def direct_sales_money(material, user=None):
    """Direct-sale money (full amount, no commission), per material."""
    Direct = _model("sales.DirectSalePayment")
    qs = Direct.objects.filter(material_type=material).exclude(
        status="rejected")
    if user is not None:
        qs = qs.filter(recorded_by_id=user.pk)
    return _agg(qs, "expected_company_amount")


def manager_sales_money(material):
    """Expected company money from SM sales (own + team), per material."""
    Sale = _model("commerce.ReportedSale")
    from .team_sales import team_expected_total
    return dec(_agg(Sale.objects.filter(material=material),
                    "expected_company_amount")) \
        + dec(team_expected_total(material=material))


def _pack_price(channel, material, size_kg):
    """Current pack price; fallbacks documented, never invented.

    MD-set PriceConfig for the channel (sales_manager / company), else
    the other channel's price, else the latest actual sale unit price
    for that material scaled to this pack size, else 0.
    """
    PriceConfig = _model("pricing.PriceConfig")
    size = dec(size_kg, Decimal("10"))
    label = f"{int(size)}kg" if size == size.to_integral_value() else "10kg"
    for ch in dict.fromkeys((channel, "sales_manager", "company")):
        price = PriceConfig.get_active_price(ch, material, label,
                                             date.today())
        if price:
            return dec(price, Decimal("0"))
    if channel == "company":
        Direct = _model("sales.DirectSalePayment")
        last = (Direct.objects.filter(material_type=material)
                .exclude(status="rejected").order_by("-date", "-id").first())
        if last is not None:
            sold_size = dec(str(last.product_size).replace("kg", ""),
                            Decimal("10"))
            return dec(last.unit_price) * size / sold_size
    Sale = _model("commerce.ReportedSale")
    last = (Sale.objects.filter(material=material)
            .order_by("-date", "-id").first())
    if last is not None:
        return dec(last.unit_price) * size / dec(last.pack_size_kg,
                                                  Decimal("10"))
    return Decimal("0")


def _expected_pack_value(officer_role, material, size_kg):
    """Expected company money per unsold pack given out of the store.

    Sales manager packs: SM price net of retained commission.
    GM packs (direct sales): company price in full, no commission.
    """
    if officer_role == "sales_manager":
        from pricing.retained import active_pct
        price = _pack_price("sales_manager", material, size_kg)
        size_label = f"{int(dec(size_kg, Decimal('10')))}kg"
        pct = active_pct(material, size_label)
        return price * (Decimal("100") - pct) / Decimal("100")
    return _pack_price("company", material, size_kg)


def expected_goods_money(material):
    """Expected money from unsold packs issued to SM/GM, per material."""
    Stock = _model("bag_stock.SalesManagerStock")
    total = Decimal("0")
    for row in Stock.objects.filter(material=material).select_related(
            "officer"):
        role = A.role_of(row.officer)
        if role not in ("sales_manager", "gm"):
            continue
        total += row.packs * _expected_pack_value(role, material,
                                                  row.pack_size_kg)
    # Goods given to team members are still collected, unsold goods:
    # their expected money counts until sold/returned (2026-12-27).
    from .team_sales import all_team_goods
    total += all_team_goods()[material] * _expected_pack_value(
        "sales_manager", material, Decimal("10"))
    return total


def _manager_money_allocation(gm):
    """Manager money received by GM, allocated wheat/maize.

    A money handover carries no material, so each SM->GM receipt is
    allocated by that sender's reported-sale expected-money mix
    (wheat vs maize; equal split if the sender has no sales). GM->MD
    sends are attributed across the GM's whole cash pool (manager
    receipts + direct-sales money + bran cash) in proportion, and the
    manager share is deducted from the manager pool by the same mix.
    Returns (held, received, manager_sent_total) dicts/Decimal.
    """
    Receipt = _model("commerce.MoneyHandoverReceipt")
    Handover = _model("commerce.MoneyHandover")
    Sale = _model("commerce.ReportedSale")
    received = {m: Decimal("0") for m in MATERIALS}
    receipts = (Receipt.objects.filter(actor_id=gm.pk,
                                       handover__route="sales_to_gm")
                .select_related("handover"))
    from .team_sales import sold_money_by_material
    for r in receipts:
        sender_id = r.handover.sender_id
        # Own + team sold mix (team money is SM money too).
        mix = sold_money_by_material(sender_id)
        pool = sum(mix.values())
        for m in MATERIALS:
            share = (mix[m] / pool) if pool > 0 else Decimal("0.5")
            received[m] += dec(r.amount) * share
    received_total = sum(received.values())
    direct_total = sum(direct_sales_money(m, gm) for m in MATERIALS)
    BrandSale = _model("production.BrandSale")
    bran_cash = _agg(BrandSale.objects.filter(recorded_by_id=gm.pk),
                     "amount_cash")
    cash_pool = received_total + direct_total + bran_cash
    # Pending GM->MD sends stay in the GM's custody until the MD
    # accepts (records a receipt); only accepted money leaves the pool.
    sent_to_md = _agg(Receipt.objects.filter(
        handover__sender_id=gm.pk, handover__route="gm_to_md"), "amount")
    manager_sent = (sent_to_md * received_total / cash_pool
                    if cash_pool > 0 else Decimal("0"))
    manager_sent = min(manager_sent, received_total)
    held = {}
    for m in MATERIALS:
        share = (received[m] / received_total
                 if received_total > 0 else Decimal("0"))
        held[m] = max(Decimal("0"), received[m] - manager_sent * share)
    return held, received, manager_sent


def manager_money_held(gm):
    return _manager_money_allocation(gm)[0]


def md_balances():
    rows = []
    for mat in MATERIALS:
        direct = direct_sales_money(mat)
        manager = manager_sales_money(mat)
        rows.append(_balance(f"direct_sales_{mat}", f"Direct {mat.title()}",
                             mat, "naira", direct))
        rows.append(_balance(f"manager_sales_{mat}",
                             f"Manager {mat.title()}", mat, "naira", manager))
        rows.append(_balance(f"total_sales_{mat}", f"Total {mat.title()}",
                             mat, "naira", direct + manager))
        rows.append(_balance(f"expected_goods_{mat}",
                             f"Expected {mat.title()}", mat, "naira",
                             expected_goods_money(mat)))
    # Group by card type, wheat then maize within each pair is already
    # per-material above; reorder to pairs for a neat grid.
    order = {"direct_sales": 0, "manager_sales": 1, "total_sales": 2,
             "expected_goods": 3}
    rows.sort(key=lambda b: (order[b["key"].rsplit("_", 1)[0]],
                             MATERIALS.index(b["material"])))
    return rows


def gm_balances(gm):
    held = manager_money_held(gm)
    Stock = _model("bag_stock.SalesManagerStock")
    rows = []
    for mat in MATERIALS:
        rows.append(_balance(f"direct_sales_{mat}", f"Direct {mat.title()}",
                             mat, "naira", direct_sales_money(mat, gm)))
    for mat in MATERIALS:
        rows.append(_balance(f"manager_money_{mat}",
                             f"Manager {mat.title()}", mat, "naira",
                             held[mat]))
    for mat in MATERIALS:
        packs = Stock.objects.filter(officer_id=gm.pk, material=mat)\
            .aggregate(n=Sum("packs"))["n"] or 0
        rows.append(_balance(f"goods_{mat}", f"Goods {mat.title()}", mat,
                             "packs", packs, pack_size_kg=10))
    return rows


def sm_sold_money(sm):
    """Money from goods sold still with the SM, per material.

    Gross expected company money from own + team sales, less money the
    GM has accepted from the SM allocated by the sold mix. The pair
    sums to money_in_hand minus any (material-less) opening money.
    """
    from .team_sales import sold_money_by_material
    sold = sold_money_by_material(sm.pk)
    pool = sum(sold.values())
    Receipt = _model("commerce.MoneyHandoverReceipt")
    accepted = _agg(Receipt.objects.filter(handover__sender_id=sm.pk),
                    "amount")
    held = {}
    for m in MATERIALS:
        share = sold[m] / pool if pool > 0 else Decimal("0")
        held[m] = sold[m] - dec(accepted) * share
    return held, sold


def sm_expected_goods_money(sm):
    """Expected amount for goods collected from the company, unsold.

    Packs in the SM's hand plus packs with team members, per material,
    at the SM price net of retained commission.
    """
    from .team_sales import all_team_goods
    Stock = _model("bag_stock.SalesManagerStock")
    team = all_team_goods()
    out = {}
    for mat in MATERIALS:
        packs = Decimal(Stock.objects.filter(
            officer_id=sm.pk, material=mat).aggregate(
            n=Sum("packs"))["n"] or 0) + team[mat]
        out[mat] = packs * _expected_pack_value(
            "sales_manager", mat, Decimal("10"))
    return out


def sm_balances(sm):
    """SM small cards (owner 2026-12-27): packs, sold money and
    expected goods money, each wheat/maize, plus company money total
    and retained commission for the existing app/history keys."""
    Stock = _model("bag_stock.SalesManagerStock")
    rows = []
    for mat in MATERIALS:
        packs = Stock.objects.filter(officer_id=sm.pk, material=mat)\
            .aggregate(n=Sum("packs"))["n"] or 0
        rows.append(_balance("packs_in_hand", f"Packs {mat.title()}",
                             mat, "packs", packs, pack_size_kg=10))
    sold_held, _sold_gross = sm_sold_money(sm)
    for mat in MATERIALS:
        rows.append(_balance(f"sold_money_{mat}", f"Sold {mat.title()}",
                             mat, "naira", sold_held[mat]))
    expected = sm_expected_goods_money(sm)
    for mat in MATERIALS:
        rows.append(_balance(f"expected_goods_{mat}",
                             f"Expected {mat.title()}", mat, "naira",
                             expected[mat]))
    rows.append(_balance("money_in_hand", "Company Money", None, "naira",
                         money_in_hand(sm, "sales_manager")))
    rows.append(_balance("commission_retained", "Commission", None,
                         "naira",
                         commission_retained_total(sm, "sales_manager")))
    return rows


def custody_history(target, limit=50, role_override=None):
    """Real records performed by/for this staff, newest first.

    Each row carries resource + record_id so the app can open the full
    receipt for that record. Short two-word titles only.
    """
    items = []

    def add(kind, label, material, qty, unit, ref, when, on=None,
            balance_key=None, direction=None, resource=None, record_id=None):
        items.append({"kind": kind, "label": label, "material": material,
                      "balance_key": balance_key,
                      "unique_balance_key": (balance_key if not material or
                          not balance_key or balance_key.endswith(f"_{material}")
                          else f"{balance_key}_{material}"),
                      "direction": direction,
                      "quantity": num(qty), "unit": unit,
                      "unit_label": "₦" if unit == "naira" else unit,
                      "material_label": material.title() if material else None,
                      "reference": ref,
                      "resource": resource, "record_id": record_id,
                      "date": (on or (when.date() if when else None)).isoformat()
                      if (on or when) else None,
                      "created_at": when.isoformat() if when else None,
                      "_sort": when})

    def mat(m):
        return (m or "").title()


    role = role_override or A.role_of(target)
    if role in ("md", "gm"):
        # Money-dashboard history only (owner 2026-12-25): rows keyed to
        # the MD/GM cards so tapping a card shows its records.
        Direct = _model("sales.DirectSalePayment")
        direct_qs = Direct.objects.exclude(status="rejected")
        if role == "gm":
            direct_qs = direct_qs.filter(recorded_by_id=target.pk)
        for s_ in direct_qs[:50]:
            add("direct_sale_money", f"Direct {mat(s_.material_type)}",
                s_.material_type, s_.expected_company_amount, "naira",
                f"direct_sale:{s_.pk}", s_.created_at, s_.date,
                balance_key=f"direct_sales_{s_.material_type}",
                direction="in", resource="direct-sales", record_id=s_.pk)
            if role == "md":
                add("total_sale_money", f"Total {mat(s_.material_type)}",
                    s_.material_type, s_.expected_company_amount, "naira",
                    f"direct_sale:{s_.pk}", s_.created_at, s_.date,
                    balance_key=f"total_sales_{s_.material_type}",
                    direction="in", resource="direct-sales",
                    record_id=s_.pk)
            if role == "gm":
                add("direct_sale_goods", f"Goods {mat(s_.material_type)}",
                    s_.material_type, s_.qty_sold, "packs",
                    f"direct_sale:{s_.pk}", s_.created_at, s_.date,
                    balance_key=f"goods_{s_.material_type}",
                    direction="out", resource="direct-sales",
                    record_id=s_.pk)
        if role == "md":
            Reported = _model("commerce.ReportedSale")
            for r in Reported.objects.all()[:50]:
                add("manager_sale_money", f"Manager {mat(r.material)}",
                    r.material, r.expected_company_amount, "naira",
                    f"reported_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"manager_sales_{r.material}",
                    direction="in", resource="reported-sales",
                    record_id=r.pk)
                add("total_sale_money", f"Total {mat(r.material)}",
                    r.material, r.expected_company_amount, "naira",
                    f"reported_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"total_sales_{r.material}",
                    direction="in", resource="reported-sales",
                    record_id=r.pk)
            TeamResult = _model("sales.SalesResult")
            for r in TeamResult.objects.filter(is_corrected=False)[:50]:
                add("manager_sale_money", f"Manager {mat(r.material_type)}",
                    r.material_type, r.net_due_to_company, "naira",
                    f"team_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"manager_sales_{r.material_type}",
                    direction="in", resource="team-sales", record_id=r.pk)
                add("total_sale_money", f"Total {mat(r.material_type)}",
                    r.material_type, r.net_due_to_company, "naira",
                    f"team_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"total_sales_{r.material_type}",
                    direction="in", resource="team-sales", record_id=r.pk)
            Goods = _model("bag_stock.SalesGoodsHandover")
            for h in Goods.objects.filter(status__in=("received", "resolved")).select_related("recipient")[:50]:
                recip_role = A.role_of(h.recipient)
                if recip_role not in ("sales_manager", "gm"):
                    continue
                value = h.packs * _expected_pack_value(
                    recip_role, h.material, h.pack_size_kg)
                add("expected_goods", f"Expected {mat(h.material)}",
                    h.material, value, "naira",
                    f"sales_handover:{h.pk}", h.created_at, h.date,
                    balance_key=f"expected_goods_{h.material}",
                    direction="in", resource="sales-handovers",
                    record_id=h.pk)
        if role == "gm":
            Goods = _model("bag_stock.SalesGoodsHandover")
            for h in Goods.objects.filter(recipient_id=target.pk, status__in=("received", "resolved"))[:50]:
                add("goods_collected", f"Goods {mat(h.material)}",
                    h.material, h.packs, "packs",
                    f"sales_handover:{h.pk}", h.created_at, h.date,
                    balance_key=f"goods_{h.material}", direction="in",
                    resource="sales-handovers", record_id=h.pk)
            held, received, manager_sent = _manager_money_allocation(target)
            received_total = sum(received.values())
            Receipt = _model("commerce.MoneyHandoverReceipt")
            Sale = _model("commerce.ReportedSale")
            for r in Receipt.objects.filter(
                    actor_id=target.pk,
                    handover__route="sales_to_gm").select_related(
                    "handover")[:50]:
                mix = {m: _agg(Sale.objects.filter(
                    recorded_by_id=r.handover.sender_id, material=m),
                    "expected_company_amount") for m in MATERIALS}
                pool = sum(mix.values())
                for m in MATERIALS:
                    share = (mix[m] / pool) if pool > 0 \
                        else Decimal("0.5")
                    amount = dec(r.amount) * share
                    if amount:
                        add("manager_money_received", f"Manager {mat(m)}",
                            m, amount, "naira",
                            f"money_handover:{r.handover_id}",
                            r.created_at, r.handover.date,
                            balance_key=f"manager_money_{m}",
                            direction="in", resource="money-handovers",
                            record_id=r.handover_id)
            Handover = _model("commerce.MoneyHandover")
            sent_total = _agg(Receipt.objects.filter(
                handover__sender_id=target.pk,
                handover__route="gm_to_md"), "amount")
            for h in Handover.objects.filter(
                    sender_id=target.pk, route="gm_to_md",
                    status="confirmed")[:50]:
                # Manager share of this send, split by received mix.
                share_of_pool = (manager_sent / sent_total
                                 if sent_total > 0 else Decimal("0"))
                for m in MATERIALS:
                    mix_share = (received[m] / received_total
                                 if received_total > 0 else Decimal("0"))
                    amount = dec(h.amount) * share_of_pool * mix_share
                    if amount:
                        add("manager_money_sent", f"Manager {mat(m)}", m,
                            amount, "naira", f"money_handover:{h.pk}",
                            h.created_at, h.date,
                            balance_key=f"manager_money_{m}",
                            direction="out", resource="money-handovers",
                            record_id=h.pk)
        items.sort(key=lambda x: x["_sort"] or timezone.now(), reverse=True)
        for item in items:
            item.pop("_sort", None)
        return items[:limit]

    # Raw store history: receipts in, cleaning out/in (Stage 2).
    Receipt = _model("procurement.RawMaterialReceipt")
    for r in Receipt.objects.filter(received_by_id=target.pk)[:50]:
        add("raw_receipt", f"Raw {mat(r.material_type)}", r.material_type,
            r.num_bags, "bags", f"raw_receipt:{r.pk}", r.created_at, r.date,
            balance_key="raw_store_bags", direction="in",
            resource="raw-receipts", record_id=r.pk)
    Job = _model("bag_stock.CleaningJob")
    for j in Job.objects.filter(issued_by_id=target.pk)[:50]:
        add("cleaning_sent", f"Cleaning {mat(j.material)}", j.material,
            j.issued_bags, "bags", f"cleaning_job:{j.pk}", j.created_at,
            j.date, balance_key="cleaning_bags", direction="in",
            resource="cleaning-jobs", record_id=j.pk)
        add("cleaning_sent_raw", f"Raw {mat(j.material)}", j.material,
            j.issued_bags, "bags", f"cleaning_job:{j.pk}", j.created_at,
            j.date, balance_key="raw_store_bags", direction="out",
            resource="cleaning-jobs", record_id=j.pk)
    CReturn = _model("bag_stock.CleaningReturn")
    for r in CReturn.objects.filter(received_by_id=target.pk)[:50]:
        add("cleaning_return", f"Clean {mat(r.job.material)}",
            r.job.material, r.clean_bags, "bags",
            f"cleaning_return:{r.pk}", r.created_at, r.date,
            balance_key="clean_store_bags", direction="in",
            resource="cleaning-jobs", record_id=r.job_id)
        add("cleaning_return_out", f"Cleaning {mat(r.job.material)}",
            r.job.material, r.clean_bags, "bags",
            f"cleaning_return:{r.pk}", r.created_at, r.date,
            balance_key="cleaning_bags", direction="out",
            resource="cleaning-jobs", record_id=r.job_id)
    Movement = _model("bag_stock.BagMovement")
    for m in Movement.objects.filter(recorded_by_id=target.pk).exclude(
            kind__in=("receipt", "cleaning_issue", "cleaning_input",
                      "cleaning_output", "milling_input",
                      "production_accepted"))[:50]:
        add("bag_movement", f"Bags {mat(m.material)}", m.material, m.bags,
            "bags", f"bag_movement:{m.pk}", m.created_at, m.occurred_on,
            balance_key=("clean_bags_in_hand" if m.to_location == "production"
                         else f"{m.to_location}_bags" if m.to_location
                         else f"{m.from_location}_bags"),
            direction="in" if m.to_location else "out",
            resource="bag-movements", record_id=m.pk)
    Event = _model("bag_stock.FinishedStockEvent")
    for e in Event.objects.filter(recorded_by_id=target.pk).exclude(
            kind__in=("packaged", "sent", "received", "returned"))[:50]:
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
        add("milling_bags_used", f"Clean {mat(r.material)}", r.material, r.bags, "bags",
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
            add("packaging_flour_used", f"Flour {mat(r.material)}", r.material,
                r.powder_used_kg, "kg", f"packaging_record:{r.pk}",
                r.created_at, r.date, balance_key="milled_flour",
                direction="out", resource="packaging-records", record_id=r.pk)
    # Handovers performed by / for this staff.
    Transfer = _model("bag_stock.ProductionTransfer")
    for h in Transfer.objects.filter(sent_by_id=target.pk, status="accepted")[:50]:
        add("production_handover_sent", f"Clean {mat(h.material)}", h.material,
            h.bags, "bags", f"production_handover:{h.pk}", h.created_at,
            h.date, balance_key="clean_store_bags", direction="out",
            resource="production-handovers", record_id=h.pk)
    for h in Transfer.objects.filter(recipient_id=target.pk, status="accepted")[:50]:
        add("production_handover_received", f"Clean {mat(h.material)}",
            h.material, h.bags, "bags", f"production_handover:{h.pk}",
            h.created_at, h.date, balance_key="clean_bags_in_hand",
            direction="in", resource="production-handovers", record_id=h.pk)
    FinishedH = _model("bag_stock.FinishedHandover")
    for h in FinishedH.objects.filter(sent_by_id=target.pk, received_packs__gt=0)[:50]:
        add("finished_handover_sent", f"Packs {mat(h.material)}", h.material,
            h.packs, "packs", f"finished_handover:{h.pk}", h.created_at,
            h.date, balance_key="packs_in_hand", direction="out",
            resource="finished-handovers", record_id=h.pk)
    for h in FinishedH.objects.filter(recipient_id=target.pk, received_packs__gt=0)[:50]:
        add("finished_handover_received", f"Packs {mat(h.material)}",
            h.material, h.packs, "packs", f"finished_handover:{h.pk}",
            h.created_at, h.date, balance_key="finished_store_packs",
            direction="in", resource="finished-handovers", record_id=h.pk)
    Goods = _model("bag_stock.SalesGoodsHandover")
    for h in Goods.objects.filter(sent_by_id=target.pk, status__in=("received", "resolved"))[:50]:
        add("goods_sent", f"Packs {mat(h.material)}", h.material, h.packs,
            "packs", f"sales_handover:{h.pk}", h.created_at, h.date,
            balance_key="finished_store_packs", direction="out",
            resource="sales-handovers", record_id=h.pk)
    for h in Goods.objects.filter(recipient_id=target.pk, status__in=("received", "resolved"))[:50]:
        add("goods_collected", f"Goods {mat(h.material)}", h.material,
            h.packs, "packs", f"sales_handover:{h.pk}", h.created_at, h.date,
            balance_key="packs_in_hand", direction="in",
            resource="sales-handovers", record_id=h.pk)
    # Owner 2026-12-27: no bran in production custody/history.
    _bran_history = [] if A.role_of(target) == "production" else None
    BranReceipt = _model("production.BranReceipt")
    for r in ([] if _bran_history is not None else
              BranReceipt.objects.filter(received_by_id=target.pk)[:50]):
        add("bran_receipt", f"Bran {mat(r.material_type)}", r.material_type,
            r.qty_sacks, "bags", f"bran_receipt:{r.pk}", r.created_at, r.date,
            balance_key="bran_bags", direction="in",
            resource="bran-receipts", record_id=r.pk)
    BrandSale = _model("production.BrandSale")
    for r in ([] if _bran_history is not None else
              BrandSale.objects.filter(recorded_by_id=target.pk)[:50]):
        add("bran_sale", f"Bran {mat(r.material_type)}", r.material_type,
            r.qty_sacks, "bags", f"bran_sale:{r.pk}", r.created_at, r.date,
            balance_key="bran_bags", direction="out",
            resource="bran-sales", record_id=r.pk)
    for c in ([] if _bran_history is not None else
              BranCollection.objects.filter(recorded_by_id=target.pk, status="confirmed")[:50]):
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
        add("sold_money", f"Sold {mat(r.material)}", r.material,
            r.expected_company_amount, "naira", f"reported_sale:{r.pk}",
            r.created_at, r.date,
            balance_key=f"sold_money_{r.material}", direction="in",
            resource="reported-sales", record_id=r.pk)
        if r.commission_amount:
            add("commission_retained", "Commission", r.material,
                r.commission_amount, "naira", f"reported_sale:{r.pk}",
                r.created_at, r.date, balance_key="commission_retained",
                direction="in", resource="reported-sales", record_id=r.pk)
    # Team sales: company due accumulates to the SM (2026-12-27).
    TeamResult = _model("sales.SalesResult")
    for r in TeamResult.objects.filter(
            recorded_by_id=target.pk, is_corrected=False)[:50]:
        add("team_sale_expected", f"Sold {mat(r.material_type)}",
            r.material_type, r.net_due_to_company, "naira",
            f"team_sale:{r.pk}", r.created_at, r.date,
            balance_key=f"sold_money_{r.material_type}", direction="in",
            resource="team-sales", record_id=r.pk)
        add("team_sale_money", "Company Money", r.material_type,
            r.net_due_to_company, "naira", f"team_sale:{r.pk}",
            r.created_at, r.date, balance_key="money_in_hand",
            direction="in", resource="team-sales", record_id=r.pk)
        if r.commission_amount:
            add("commission_retained", "Commission", r.material_type,
                r.commission_amount, "naira", f"team_sale:{r.pk}",
                r.created_at, r.date, balance_key="commission_retained",
                direction="in", resource="team-sales", record_id=r.pk)
        if r.qty_returned:
            add("team_returned", f"Packs {mat(r.material_type)}",
                r.material_type, r.qty_returned, "packs",
                f"team_sale:{r.pk}", r.created_at, r.date,
                balance_key="packs_in_hand", direction="in",
                resource="team-sales", record_id=r.pk)
    # Expected money for goods collected from the company (SM card).
    if role == "sales_manager":
        GoodsH = _model("bag_stock.SalesGoodsHandover")
        for h in GoodsH.objects.filter(
                recipient_id=target.pk,
                status__in=("received", "resolved"))[:50]:
            value = h.packs * _expected_pack_value(
                "sales_manager", h.material, h.pack_size_kg)
            add("expected_goods", f"Expected {mat(h.material)}",
                h.material, value, "naira", f"sales_handover:{h.pk}",
                h.created_at, h.date,
                balance_key=f"expected_goods_{h.material}",
                direction="in", resource="sales-handovers",
                record_id=h.pk)
    Handover = _model("commerce.MoneyHandover")
    for h in Handover.objects.filter(sender_id=target.pk, status="confirmed")[:50]:
        add("money_sent", "Money Sent", None, h.amount, "naira",
            f"money_handover:{h.pk}", h.created_at, h.date,
            balance_key="money_in_hand", direction="out",
            resource="money-handovers", record_id=h.pk)
    for h in Handover.objects.filter(recipient_id=target.pk, status="confirmed")[:50]:
        add("money_received", "Money Received", None, h.amount, "naira",
            f"money_handover:{h.pk}", h.created_at, h.date,
            balance_key="money_in_hand", direction="in",
            resource="money-handovers", record_id=h.pk)
    items.sort(key=lambda x: x["_sort"] or timezone.now(), reverse=True)
    for item in items:
        item.pop("_sort", None)
    return items[:limit]


def custody_payload(target, role_override=None):
    role = role_override or A.role_of(target)
    balances = []
    Position = _model("bag_stock.BagPosition")
    positions = {(p.material, p.location): p.bags for p in Position.objects.all()}

    if role == "md":
        # MD dashboard: money cards only (owner 2026-12-25).
        balances = md_balances()
    elif role == "gm":
        # GM dashboard: direct money, manager money, goods only.
        balances = gm_balances(target)
    if role == "raw_store":
        # Short two-word labels; no transit/awaiting card (owner).
        labels = {"raw_store": "Raw", "clean_store": "Clean",
                  "cleaning": "Cleaning"}
        for location, label in labels.items():
            for mat in MATERIALS:
                balances.append(_balance(
                    f"{location}_bags", f"{label} {mat.title()}", mat, "bags",
                    positions.get((mat, location), 0)))
    if role == "raw_store":
        bran = bran_balance()
        for mat in MATERIALS:
            balances.append(_balance("bran_bags", f"Bran {mat.title()}",
                                     mat, "bags", bran[mat]))

    Holding = _model("bag_stock.ProductionHolding")
    Powder = _model("bag_stock.PowderHolding")
    FinishedProd = _model("bag_stock.FinishedProductionStock")
    if role == "production":
        held = {h.material: h.bags for h in
                Holding.objects.filter(officer_id=target.pk)}
        for mat in MATERIALS:
            balances.append(_balance(
                "clean_bags_in_hand", f"Clean {mat.title()}", mat,
                "bags", held.get(mat, 0)))
    if role == "production":
        powder = {h.material: h.kg for h in
                  Powder.objects.filter(officer_id=target.pk)}
        for mat in MATERIALS:
            kg = powder.get(mat)
            balances.append(_balance(
                "milled_flour", f"Flour {mat.title()}", mat, "kg",
                kg if kg is not None else 0))
    if role == "production":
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

    if role == "finished_store":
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

    if role == "sales_manager":
        balances.extend(sm_balances(target))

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
        "money_naira": money_str(
            money_in_hand(target, role) if role == "sales_manager"
            else sum(dec(b["quantity"], Decimal("0")) for b in balances
                     if b["unit"] == "naira"
                     and not b["key"].startswith("total_sales"))),
        "expected_company_money_in_hand": money_str(
            money_in_hand(target, role))
        if role == "sales_manager" else "0.00",
        "commission_retained_naira": money_str(
            commission_retained_total(target, role)),
        # SM cards (2026-12-27): sold money + expected goods money,
        # per material and total. Sold pair sums to money_in_hand
        # less material-less opening money.
        "sold_money_by_material": {
            m: money_str(next(
                (b["quantity"] for b in balances
                 if b["key"] == f"sold_money_{m}"), 0))
            for m in MATERIALS},
        "total_sold_money": money_str(sum(
            dec(b["quantity"], Decimal("0")) for b in balances
            if b["key"].startswith("sold_money_"))),
        "expected_goods_by_material": {
            m: money_str(next(
                (b["quantity"] for b in balances
                 if b["key"] == f"expected_goods_{m}"), 0))
            for m in MATERIALS},
        "total_expected_goods_money": money_str(sum(
            dec(b["quantity"], Decimal("0")) for b in balances
            if b["key"].startswith("expected_goods_"))),
        "expected_goods_money": money_str(sum(
            dec(b["quantity"], Decimal("0")) for b in balances
            if b["key"].startswith("expected_goods_"))),
    }
    if role == "production":
        totals.pop("bran_bags_by_material", None)
        totals.pop("total_bran_bags", None)
        balances = [b for b in balances if b["key"] != "bran_bags"]
    try:
        from .notifications import unread_count as _unread_count
        _unread = _unread_count(target.pk)
    except Exception:
        _unread = Notification.objects.filter(
            user_id=target.pk, is_read=False, read_at__isnull=True).count()
    try:
        from .role_management import effective_roles as _eff_roles
        _roles = _eff_roles(target)
    except Exception:
        _roles = [role] if role else []
    return {"user": user_out(target), "role": role, "roles": _roles,
            "home_screen_id": HOME_SCREEN.get(role),
            "balances": balances, "totals": totals,
            "notifications_unread": _unread, "unread_count": _unread,
            "history": custody_history(target, role_override=role)}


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



def staff_inventories(request, ep, user, role, data, pid):
    """GET /api/v1/staff-inventories/ — MD only.

    Every staff member with role and their in-hand balances (wheat and
    maize separate, same balance rows as custody) for the MD oversight
    staff-inventories grid. Tap-through uses custody/staff/{id}/ or
    staff/{id}/view-as/ for the summary/history.
    """
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the MD can view staff inventories.")
    User = A.user_model()
    staff = []
    for member in User.objects.all().order_by("full_name", "id"):
        member_role = A.role_of(member)
        if not member_role:
            continue
        payload = custody_payload(member)
        by_material = {m: [b for b in payload["balances"]
                           if b["material"] == m] for m in MATERIALS}
        staff.append({
            "user": payload["user"], "role": member_role,
            "home_screen_id": payload["home_screen_id"],
            "balances": payload["balances"],
            "balances_by_material": by_material,
            "totals": payload["totals"],
        })
    return ok(staff)


def custody_view(request, ep, user, role, data, pid):
    path = ep["path"]
    if path == "/api/v1/custody/me/":
        _want = (request.GET.get("role") or "").strip()
        if _want:
            from .role_management import effective_roles as _eff
            if _want not in _eff(user):
                return err(403, "forbidden_role",
                           "You do not hold or cover that role.")
            return ok(custody_payload(user, role_override=_want))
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
            # custody_payload already carries the attention unread count;
            # keep the same number here (no phantom FYI/read_at rows).
            "notifications_unread": payload.get("notifications_unread", 0),
            "unread_count": payload.get("unread_count", 0),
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
    if powder >= expected * MILLING_OK_RATIO:
        flag_level = "ok"
    elif powder > expected * MILLING_WARNING_RATIO:
        flag_level = "warning"
    else:
        flag_level = "critical"
    low = flag_level == "critical"
    Holding = _model("bag_stock.ProductionHolding")
    Powder = _model("bag_stock.PowderHolding")
    Milling = _model("bag_stock.MillingRecord")
    Position = _model("bag_stock.BagPosition")
    Movement = _model("bag_stock.BagMovement")
    with transaction.atomic():
        holding, _ = Holding.objects.get_or_create(
            officer=user, material=material)
        if bags > holding.bags:
            from .stage2 import insufficient
            _e = insufficient(holding.bags, bags,
                              f"clean {material} bags")
            return err(_e.status, _e.code, _e.message, _e.fields)
        shortfall = False
        record = Milling.objects.create(
            date=on, material=material, shift=shift, bags=bags,
            input_weight_kg=dec(data.get("input_weight_kg")),
            powder_kg=powder,
            powder_bags=data.get("powder_bags") or None,
            machine="",  # machine field removed; legacy value ignored
            note=str(data.get("note") or "")[:500], officer=user,
            review_status="needs_review"
            if (flag_level != "ok" or shortfall) else "normal",
            review_note=(f"{flag_level.title()}: flour below expected "
                         f"(83 kg/bag)."
                         if flag_level != "ok" else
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
            extra_roles=("gm",), reference=f"api:milling-records:{record.pk}",
            dedupe_suffix="recorded",
            payload={"resource": "milling-records", "record_id": record.pk, "material": material, "bags": bags, "shift": shift})
    if flag_level == "warning" and not shortfall:
        _notify("needs_review", actor=user, sender=user, receiver=user,
                extra_roles=("gm",),
                reference=f"api:milling-records:{record.pk}",
                dedupe_suffix="flour_warning",
                payload={"resource": "milling-records", "record_id": record.pk, "material": material, "bags_used": bags,
                         "powder_kg": str(powder),
                         "expected_flour_kg": str(expected),
                         "flag_level": "warning"})
    if low or shortfall:
        _notify("needs_review", actor=user, sender=user, receiver=user,
                extra_roles=("md",),
                reference=f"api:milling-records:{record.pk}",
                dedupe_suffix="low_flour" if low else "custody_shortfall",
                payload={"resource": "milling-records", "record_id": record.pk, "material": material, "bags_used": bags,
                         "powder_kg": str(powder),
                         "expected_flour_kg": str(expected),
                         "flag_level": flag_level})
    out = serialize(record, role)
    out.update({
        "bags_used": bags,
        "expected_flour_kg": num(expected),
        "expected_10kg_packs": expected_packs,
        "expected_packs_kg": expected_packs * 10,
        "remainder_kg": num(remainder),
        "flag_level": flag_level,
        "flagged_for_md": bool(low or shortfall),
        "flagged_for_gm": flag_level == "warning",
        "clean_bags_balance": holding.bags,
        "milled_flour_balance_kg": num(stock.kg),
    })
    return ok(out, 201)


def packaging_create(user, role, data):
    material, shift, on = _production_defaults(data)
    size = dec(data.get("pack_size_kg", data.get("pack_size")), Decimal("10"))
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
    # Owner 2026-12-27: flour used is calculated and locked
    # (8 packs x 10 kg = 80 kg); any client figure is ignored.
    # Packaging tier removed: always normal, no warning/critical.
    expected = size * packs
    used = expected
    flag_level = "normal"
    Powder = _model("bag_stock.PowderHolding")
    Packaging = _model("bag_stock.PackagingRecord")
    FinishedProd = _model("bag_stock.FinishedProductionStock")
    Event = _model("bag_stock.FinishedStockEvent")
    with transaction.atomic():
        stock, _ = Powder.objects.get_or_create(officer=user, material=material)
        if used > (stock.kg or Decimal("0")):
            from .stage2 import insufficient
            _e = insufficient(stock.kg or Decimal("0"), used,
                              f"{material} flour kg")
            return err(_e.status, _e.code, _e.message, _e.fields)
        record = Packaging.objects.create(
            date=on, material=material, shift=shift, powder_used_kg=used,
            powder_used_bags=data.get("powder_used_bags") or None,
            packs=packs, pack_size_kg=size, officer=user,
            review_status="normal", note=note[:500],
            review_note=note[:300])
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
            reference=f"api:packaging-records:{record.pk}",
            dedupe_suffix="recorded",
            payload={"resource": "packaging-records", "record_id": record.pk, "material": material, "packs": packs,
                     "pack_size_kg": str(size)})
    out = serialize(record, role)
    out.update({
        "expected_flour_kg": num(expected),
        "actual_flour_kg": num(used),
        "excess_kg": 0,
        "flag_level": flag_level,
        "flagged_for_md": False,
        "flagged_for_gm": False,
        "milled_flour_balance_kg": num(stock.kg),
        "packs_in_hand": finished.packs,
    })
    return ok(out, 201)


# ------------------------------------------- custody hooks for API lane ----
# Owner 2026-12-26 handover workflow: sending only puts the handover in
# the receiver's pending queue. Goods/money REMAIN in the sender's
# custody/balance until the receiver accepts; the move below happens
# exactly once, on accept (the status transition guards re-accept).
# Reject/return moves nothing — the goods never left the sender.
# Shortfalls (sender balance below the accepted quantity, e.g. before
# opening balances are loaded) clamp at zero and are flagged, never
# blocked, matching the record-and-flag rule.

def _debit_stock(model_label, packs, **flt):
    """Deduct packs from a stock row; returns shortfall packs (>0 if the
    recorded balance could not cover the accepted quantity)."""
    Stock = _model(model_label)
    stock = Stock.objects.filter(**flt).first()
    have = stock.packs if stock else 0
    if stock:
        stock.packs = max(0, stock.packs - int(packs))
        stock.save(update_fields=["packs"])
    return max(0, int(packs) - have)


def _credit_stock(model_label, packs, **flt):
    Stock = _model(model_label)
    stock, _ = Stock.objects.get_or_create(**flt)
    stock.packs += int(packs)
    stock.save(update_fields=["packs"])
    return stock


def accept_production_handover(transfer):
    """Receiver accepted clean bags: sender clean-store balance is
    deducted now (not on send) and the officer's holding is credited."""
    shortfall = 0
    try:
        with transaction.atomic():
            Position = _model("bag_stock.BagPosition")
            clean, _ = Position.objects.get_or_create(
                material=transfer.material, location="clean_store")
            moved = min(transfer.bags, clean.bags)
            shortfall = transfer.bags - moved
            if moved:
                clean.bags -= moved
                clean.save(update_fields=["bags"])
                prod, _ = Position.objects.get_or_create(
                    material=transfer.material, location="production")
                prod.bags += moved
                prod.save(update_fields=["bags"])
            Holding = _model("bag_stock.ProductionHolding")
            holding, _ = Holding.objects.get_or_create(
                officer_id=transfer.recipient_id, material=transfer.material)
            holding.bags += transfer.bags
            holding.save(update_fields=["bags"])
    except Exception:
        _log.exception("production handover accept move failed")
    return shortfall


def accept_finished_handover(handover, packs):
    """Finished store accepted `packs`: production packs move to the
    finished store now (partial receipts move only their packs)."""
    shortfall = 0
    try:
        with transaction.atomic():
            shortfall = _debit_stock(
                "bag_stock.FinishedProductionStock", packs,
                officer_id=handover.sent_by_id, material=handover.material,
                pack_size_kg=handover.pack_size_kg)
            _credit_stock(
                "bag_stock.FinishedStoreStock", packs,
                material=handover.material,
                pack_size_kg=handover.pack_size_kg)
    except Exception:
        _log.exception("finished handover accept move failed")
    return shortfall


def accept_sales_handover(handover):
    """SM/GM/MD accepted goods: finished-store packs move to the
    receiver's in-hand stock now (not on send)."""
    shortfall = 0
    try:
        with transaction.atomic():
            shortfall = _debit_stock(
                "bag_stock.FinishedStoreStock", handover.packs,
                material=handover.material,
                pack_size_kg=handover.pack_size_kg)
            _credit_stock(
                "bag_stock.SalesManagerStock", handover.packs,
                officer_id=handover.recipient_id, material=handover.material,
                pack_size_kg=handover.pack_size_kg)
    except Exception:
        _log.exception("sales handover accept move failed")
    return shortfall


def accept_warehouse_delivery(delivery):
    """Warehouse receiver confirmed: goods leave finished-store stock."""
    shortfall = 0
    try:
        size = Decimal(str(delivery.product_size).replace("kg", "")
                       or "10")
        with transaction.atomic():
            shortfall = _debit_stock(
                "bag_stock.FinishedStoreStock", delivery.quantity,
                material=delivery.material_type, pack_size_kg=size)
    except Exception:
        _log.exception("warehouse delivery accept move failed")
    return shortfall


def debit_direct_sale_goods(sale):
    """GM direct sale: goods leave the GM's in-hand balance."""
    try:
        size = Decimal(str(getattr(sale, "product_size", "10kg")).replace("kg", "") or "10")
        _debit_stock("bag_stock.SalesManagerStock", int(sale.qty_sold),
                     officer_id=sale.recorded_by_id,
                     material=sale.material_type, pack_size_kg=size)
    except Exception:
        _log.exception("direct sale goods debit failed")


# ----------------------------------------------------------- corrections ----
# Whitelisted editable fields only. Status, decision, confirmation and
# money-amount fields are never editable through a correction.
CORRECTION_WHITELIST = {
    "milling-records": ("bag_stock.MillingRecord",
        ("date", "material", "shift", "bags", "powder_kg", "powder_bags",
         "input_weight_kg")),
    "packaging-records": ("bag_stock.PackagingRecord",
        ("date", "material", "shift", "packs", "pack_size_kg")),
    "cleaning-jobs": ("bag_stock.CleaningJob",
        ("date", "material", "cleaner", "issued_bags", "weight_kg")),
    "production-handovers": ("bag_stock.ProductionTransfer",
        ("date", "material", "bags", "weight_kg")),
    "finished-handovers": ("bag_stock.FinishedHandover",
        ("date", "material", "packs", "pack_size_kg")),
    "sales-handovers": ("bag_stock.SalesGoodsHandover",
        ("date", "material", "packs", "pack_size_kg")),
    "expenses": ("pricing.OperationalExpense",
        ("date", "description", "notes", "amount")),
    "reported-sales": ("commerce.ReportedSale",
        ("date", "material", "packs", "pack_size_kg",
         "buyer", "notes")),
    "money-handovers": ("commerce.MoneyHandover",
        ("date", "reference", "note", "method")),
    "bran-collections": (None,
        ("material", "customer_name", "customer_phone", "bags", "note")),
    "raw-receipts": ("procurement.RawMaterialReceipt",
        ("date", "material_type", "supplier", "num_bags",
         "approx_weight_kg", "reference_no", "notes")),
    "direct-sales": ("sales.DirectSalePayment",
        ("date", "material_type", "qty_sold", "buyer_name",
         "customer_phone", "customer_location", "notes")),
    "distributions": ("sales.SalesDistributionRecord",
        ("date", "material_type", "qty_given", "notes")),
    "warehouse-deliveries": ("finished_store.WarehouseDelivery",
        ("date", "material_type", "quantity", "driver_name",
         "driver_phone", "state", "warehouse_name", "delivery_name",
         "supply_to", "supply_to_phone", "notes")),
    "bran-receipts": ("production.BranReceipt",
        ("date", "material_type", "qty_sacks", "notes")),
    "money-handovers-amount": ("commerce.MoneyHandover",
        ("date", "reference", "note", "method")),
}


def _correction_target(c):
    label, _fields = CORRECTION_WHITELIST[c.resource]
    if label is None:
        return BranCollection.objects.filter(pk=c.record_id).first()
    return _model(label).objects.filter(pk=c.record_id).first()


def _correction_out(c, role, user=None):
    from .serializers import plain_label
    _uid = getattr(user, "pk", user)
    if c.status == "pending":
        _waiting = role == "md" and _uid != c.requested_by_id
        _viewer = "waiting" if _waiting else "pending"
        _label = "Waiting" if _waiting else "Pending"
    else:
        _viewer, _label = c.status, plain_label(c.status)
    out = {"id": c.pk, "requested_by": c.requested_by_id,
           "viewer_status": _viewer, "status_label": _label,
           "direction": ("incoming" if _viewer == "waiting" else
                         "outgoing" if _uid == c.requested_by_id
                         else "oversight"),
           "resource": c.resource, "record_id": c.record_id,
           "requested_change": c.requested_change, "reason": c.reason,
           "status": c.status, "edited": c.status == "applied",
           "old_values": c.old_values, "new_values": c.new_values,
           "decided_by": c.decided_by_id,
           "decided_at": c.decided_at.isoformat() if c.decided_at else None,
           "decision_note": c.decision_note,
           "applied_by": c.applied_by_id,
           "applied_at": c.applied_at.isoformat() if c.applied_at else None,
           "created_at": c.created_at.isoformat() if c.created_at else None,
           # Owner 2026-12-26: after MD approval the edit form goes back
           # to the REQUESTER, who edits and resubmits. The app routes
           # the form by edit_by; editable_fields is the whitelist.
           "edit_by": c.requested_by_id,
           "can_edit": c.status == "approved",
           "editable_fields": list(
               CORRECTION_WHITELIST.get(c.resource, (None, ()))[1])}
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
        if role == "production" and resource.startswith("bran"):
            return err(403, "forbidden_role",
                       "Production does not handle bran.")
        probe = RecordCorrection(resource=resource, record_id=int(record_id))
        target = _correction_target(probe)
        if target is None:
            return err(404, "not_found", "Record not found.")
        # Only the record's owner or the role that owns that work may
        # ask for its correction. MD approves; he does not request.
        _owning = {
            "milling-records": ("production",),
            "packaging-records": ("production",),
            "cleaning-jobs": ("raw_store",),
            "production-handovers": ("raw_store", "production"),
            "finished-handovers": ("production", "finished_store"),
            "sales-handovers": ("finished_store", "sales_manager", "gm"),
            "expenses": ("gm",),
            "reported-sales": ("sales_manager",),
            "money-handovers": ("sales_manager", "gm"),
            "money-handovers-amount": ("sales_manager", "gm"),
            "bran-collections": ("raw_store",),
            "bran-receipts": ("raw_store",),
            "raw-receipts": ("raw_store",),
            "direct-sales": ("gm",),
            "distributions": ("sales_manager",),
            "warehouse-deliveries": ("finished_store",),
        }.get(resource, ())
        _parties = {getattr(target, a, None) for a in
                    ("recorded_by_id", "sent_by_id", "sender_id",
                     "recipient_id", "officer_id", "issued_by_id",
                     "received_by_id", "owner_id", "created_by_id")}
        if user.pk not in _parties and role not in _owning:
            return err(403, "forbidden_role",
                       "Only the staff member who owns this record can "
                       "ask for a correction.")
        c = RecordCorrection.objects.create(
            requested_by_id=user.pk, resource=resource,
            record_id=int(record_id), requested_change=change,
            reason=str(data.get("reason") or ""))
        _notify("correction_requested", actor=user, sender=user, receiver=user,
                extra_roles=("md",), reference=f"api:record_correction:{c.pk}",
                dedupe_suffix="requested",
                payload={"resource": resource, "record_id": c.record_id,
                         "correction_id": c.pk})
        return ok(_correction_out(c, role, user), 201)
    if path == "/api/v1/record-corrections/" and method == "GET":
        qs = RecordCorrection.objects.all()
        if role != "md":
            qs = qs.filter(requested_by_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_correction_out(c, role, user) for c in qs[:200]])
    c = RecordCorrection.objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if c is None:
        return err(404, "not_found", "Correction request not found.")
    if path == "/api/v1/record-corrections/{id}/" and method == "GET":
        if role != "md" and c.requested_by_id != user.pk:
            return err(403, "forbidden_role", "This request is not yours.")
        return ok(_correction_out(c, role, user))
    if path == "/api/v1/record-corrections/{id}/decision/" and method == "POST":
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD decides correction requests.")
        decision = str(data.get("decision") or "").lower()
        if decision not in ("approve", "approved", "reject", "rejected"):
            return err(422, "validation_failed",
                       "decision must be approve or reject.",
                       {"decision": ["Use approve or reject."]})
        desired = "approved" if decision.startswith("approve") else "rejected"
        keep = bool(data.get("keep_mine") or data.get("force_resolution") or
                    str(data.get("resolution") or "").lower() in
                    ("keep_mine", "keep-mine", "mine"))
        if c.status == desired or (desired == "approved" and c.status == "applied"):
            return ok({**_correction_out(c, role, user), "idempotent": True})
        if c.status != "pending" and not (keep and c.status in ("approved", "rejected")):
            return err(409, "invalid_transition",
                       f"Request is already {c.status}.")
        c.status = desired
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
                payload={"resource": c.resource, "record_id": c.record_id,
                         "correction_id": c.pk, "decision": c.status})
        return ok(_correction_out(c, role, user))
    if path == "/api/v1/record-corrections/{id}/apply/" and method == "PATCH":
        if c.requested_by_id != user.pk:
            # Owner 2026-12-26: MD approves, then the edit returns to
            # the staff member who requested it. The MD does not enter
            # the corrected data himself.
            return err(403, "forbidden_role",
                       "Only the staff member who requested this "
                       "correction can edit and resubmit it.")
        if c.status != "approved":
            return err(409, "invalid_transition",
                       "Correction must be approved by the MD first.")
        fields_in = data.get("fields") if isinstance(data.get("fields"), dict) \
            else {k: v for k, v in data.items() if k != "fields"}
        _label, allowed = CORRECTION_WHITELIST[c.resource]
        bad = [k for k in fields_in if k not in allowed]
        if bad or not fields_in:
            return err(422, "validation_failed",
                       "That part of the record cannot be corrected.",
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
        # Stage 2: corrected quantities/prices must be positive.
        from .stage2 import validate_positive
        from . import enforcement as _E2
        try:
            validate_positive(fields_in)
        except _E2.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        before = {f.name: getattr(target, f.name)
                  for f in target._meta.concrete_fields}
        for k, v in fields_in.items():
            setattr(target, k, v)
        if c.resource == "finished-handovers" and "packs" in fields_in:
            target.received_packs = min(
                int(before.get("received_packs") or 0),
                int(target.packs)
                - int(before.get("returned_packs") or 0))
        try:
            target.full_clean(exclude=[f.name for f in
                                       target._meta.concrete_fields
                                       if f.auto_created])
        except ValidationError as e:
            return err(422, "validation_failed",
                       "That change cannot be saved. Check the figures.",
                       dict(getattr(e, "message_dict", {}) or
                            {"detail": ["Check the figures."]}))
        updates = dict(fields_in)
        # Recalculate totals/money from corrected figures.
        if c.resource == "reported-sales":
            # Unit price is never trusted: re-stamp the MD sales-manager
            # price for the corrected material/size/date.
            _size = dec(target.pack_size_kg, Decimal("10"))
            _label = f"{int(_size)}kg" if _size == _size.to_integral_value() else "10kg"
            PriceConfig = _model("pricing.PriceConfig")
            price = PriceConfig.get_active_price(
                "sales_manager", target.material, _label, target.date,
                allow_future=True)
            if price is None or dec(price, Decimal("0")) <= 0:
                return err(422, "sales_manager_price_not_set",
                           "The MD has not set the sales manager price "
                           "for this material yet.",
                           {"material": ["Price not set by MD."]})
            price = dec(price).quantize(Decimal("0.01"))
            total = (price * int(target.packs)).quantize(Decimal("0.01"))
            from pricing.retained import split_sale
            pct, commission, expected = split_sale(
                total, target.material, sale_date=target.date,
                pack_size_kg=target.pack_size_kg)
            updates.update({"unit_price": price, "total": total,
                            "commission_pct": pct,
                            "commission_amount": commission,
                            "expected_company_amount": expected})
            # Stock: credit the old material/size, debit the new one.
            Stock = _model("bag_stock.SalesManagerStock")
            _old_key = (before["material"], dec(before["pack_size_kg"], Decimal("10")))
            _new_key = (target.material, _size)
            from .stage2 import staff_packs, insufficient
            if _old_key == _new_key:
                delta_packs = int(target.packs) - int(before["packs"])
                if delta_packs:
                    held = staff_packs(target.recorded_by_id, *_new_key)
                    if delta_packs > held:
                        _e = insufficient(held, delta_packs, "packs")
                        return err(_e.status, _e.code, _e.message, _e.fields)
                    row, _ = Stock.objects.get_or_create(
                        officer_id=target.recorded_by_id,
                        material=_new_key[0], pack_size_kg=_new_key[1])
                    row.packs = max(0, row.packs - delta_packs)
                    row.save(update_fields=["packs"])
            else:
                held = staff_packs(target.recorded_by_id, *_new_key)
                if int(target.packs) > held:
                    _e = insufficient(held, int(target.packs), "packs")
                    return err(_e.status, _e.code, _e.message, _e.fields)
                old_row, _ = Stock.objects.get_or_create(
                    officer_id=target.recorded_by_id,
                    material=_old_key[0], pack_size_kg=_old_key[1])
                old_row.packs += int(before["packs"])
                old_row.save(update_fields=["packs"])
                new_row, _ = Stock.objects.get_or_create(
                    officer_id=target.recorded_by_id,
                    material=_new_key[0], pack_size_kg=_new_key[1])
                new_row.packs -= int(target.packs)
                new_row.save(update_fields=["packs"])
        elif c.resource == "direct-sales":
            # Material correction re-looks-up the MD company price.
            PriceConfig = _model("pricing.PriceConfig")
            price = PriceConfig.get_active_price(
                "company", target.material_type,
                target.product_size or "10kg", target.date,
                allow_future=True)
            if price is None or dec(price, Decimal("0")) <= 0:
                return err(422, "direct_price_not_set",
                           "The MD has not set the direct-sale price "
                           "for this material yet.",
                           {"material_type": ["Price not set by MD."]})
            price = dec(price).quantize(Decimal("0.01"))
            updates["unit_price"] = price
            total = (price * int(target.qty_sold)).quantize(Decimal("0.01"))
            paid = (dec(target.amount_received_cash, Decimal("0"))
                    + dec(target.amount_received_transfer, Decimal("0")))
            updates.update({
                "total_sale_value": total,
                "expected_company_amount": total,
                "commission_pct": Decimal("0"),
                "commission_amount": Decimal("0"),
                "balance": max(Decimal("0"), total - paid),
                "payment_type": "full" if paid >= total else "partial"})
            _dsize = dec(str(target.product_size or "10kg").replace("kg", ""),
                         Decimal("10"))
            Stock = _model("bag_stock.SalesManagerStock")
            from .stage2 import staff_packs, insufficient
            if before["material_type"] == target.material_type:
                delta_qty = int(target.qty_sold) - int(before["qty_sold"])
                if delta_qty:
                    held = staff_packs(target.recorded_by_id,
                                       target.material_type, _dsize)
                    if delta_qty > held:
                        _e = insufficient(held, delta_qty, "packs")
                        return err(_e.status, _e.code, _e.message, _e.fields)
                    row, _ = Stock.objects.get_or_create(
                        officer_id=target.recorded_by_id,
                        material=target.material_type, pack_size_kg=_dsize)
                    row.packs = max(0, row.packs - delta_qty)
                    row.save(update_fields=["packs"])
            else:
                held = staff_packs(target.recorded_by_id,
                                   target.material_type, _dsize)
                if int(target.qty_sold) > held:
                    _e = insufficient(held, int(target.qty_sold), "packs")
                    return err(_e.status, _e.code, _e.message, _e.fields)
                old_row, _ = Stock.objects.get_or_create(
                    officer_id=target.recorded_by_id,
                    material=before["material_type"], pack_size_kg=_dsize)
                old_row.packs += int(before["qty_sold"])
                old_row.save(update_fields=["packs"])
                new_row, _ = Stock.objects.get_or_create(
                    officer_id=target.recorded_by_id,
                    material=target.material_type, pack_size_kg=_dsize)
                new_row.packs -= int(target.qty_sold)
                new_row.save(update_fields=["packs"])
        elif c.resource == "finished-handovers" and "packs" in fields_in:
            # Correcting packs below received adjusts received + store
            # stock by the same delta; plain error, never constraint text.
            new_packs = int(target.packs)
            received = int(before.get("received_packs") or 0)
            returned = int(before.get("returned_packs") or 0)
            if new_packs < returned:
                return err(422, "validation_failed",
                           "Packs cannot be less than packs already "
                           "returned.",
                           {"packs": ["Less than returned packs."]})
            new_received = min(received, new_packs - returned)
            delta_received = new_received - received
            updates["received_packs"] = new_received
            if delta_received:
                Store = _model("bag_stock.FinishedStoreStock")
                row, _ = Store.objects.get_or_create(
                    material=target.material,
                    pack_size_kg=target.pack_size_kg)
                if row.packs + delta_received < 0:
                    return err(422, "insufficient_balance",
                               "Finished store no longer holds enough "
                               "packs for that correction.",
                               {"held": [str(row.packs)],
                                "requested": [str(-delta_received)]})
                row.packs += delta_received
                row.save(update_fields=["packs"])
                Prod = _model("bag_stock.FinishedProductionStock")
                prow, _ = Prod.objects.get_or_create(
                    officer_id=target.sent_by_id, material=target.material,
                    pack_size_kg=target.pack_size_kg)
                prow.packs = max(0, prow.packs - delta_received)
                prow.save(update_fields=["packs"])
        elif c.resource == "raw-receipts" and "num_bags" in fields_in:
            delta_bags = int(target.num_bags) - int(before["num_bags"])
            if delta_bags:
                Position = _model("bag_stock.BagPosition")
                pos, _ = Position.objects.get_or_create(
                    material=target.material_type, location="raw_store")
                if pos.bags + delta_bags < 0:
                    return err(422, "insufficient_balance",
                               "Raw store no longer holds enough bags "
                               "for that correction.",
                               {"held": [str(pos.bags)],
                                "requested": [str(-delta_bags)]})
                pos.bags += delta_bags
                pos.save(update_fields=["bags"])
        elif c.resource == "packaging-records":
            # Flour used is locked: packs x pack size, always.
            new_used = (dec(target.pack_size_kg, Decimal("10"))
                        * int(target.packs))
            delta_used = new_used - dec(before["powder_used_kg"], Decimal("0"))
            delta_packs = int(target.packs) - int(before["packs"])
            Powder = _model("bag_stock.PowderHolding")
            Fin = _model("bag_stock.FinishedProductionStock")
            _old_pack_key = (before["material"],
                             dec(before["pack_size_kg"], Decimal("10")))
            _new_pack_key = (target.material,
                             dec(target.pack_size_kg, Decimal("10")))
            # Validate both sides before moving anything.
            if before["material"] == target.material:
                prow, _ = Powder.objects.get_or_create(
                    officer_id=target.officer_id, material=target.material)
                if delta_used > (prow.kg or Decimal("0")):
                    return err(422, "insufficient_balance",
                               "Not enough flour held for that correction.",
                               {"held": [str(prow.kg)],
                                "requested": [str(delta_used)]})
            else:
                prow, _ = Powder.objects.get_or_create(
                    officer_id=target.officer_id, material=target.material)
                if new_used > (prow.kg or Decimal("0")):
                    return err(422, "insufficient_balance",
                               "Not enough flour held for that correction.",
                               {"held": [str(prow.kg)],
                                "requested": [str(new_used)]})
            if _old_pack_key == _new_pack_key:
                frow, _ = Fin.objects.get_or_create(
                    officer_id=target.officer_id, material=_new_pack_key[0],
                    pack_size_kg=_new_pack_key[1])
                if frow.packs + delta_packs < 0:
                    return err(422, "insufficient_balance",
                               "Packs already sent onward.",
                               {"held": [str(frow.packs)],
                                "requested": [str(-delta_packs)]})
            else:
                old_frow, _ = Fin.objects.get_or_create(
                    officer_id=target.officer_id, material=_old_pack_key[0],
                    pack_size_kg=_old_pack_key[1])
                if old_frow.packs < int(before["packs"]):
                    return err(422, "insufficient_balance",
                               "Packs already sent onward.",
                               {"held": [str(old_frow.packs)],
                                "requested": [str(before["packs"])]})
            # Flour: credit old material, debit new material.
            if before["material"] == target.material:
                prow.kg = (prow.kg or Decimal("0")) - delta_used
                prow.save(update_fields=["kg"])
            else:
                old_prow, _ = Powder.objects.get_or_create(
                    officer_id=target.officer_id, material=before["material"])
                old_prow.kg = (old_prow.kg or Decimal("0")) + dec(
                    before["powder_used_kg"], Decimal("0"))
                old_prow.save(update_fields=["kg"])
                prow.kg = (prow.kg or Decimal("0")) - new_used
                prow.save(update_fields=["kg"])
            # Packs: debit the old size/material row, credit the new.
            if _old_pack_key == _new_pack_key:
                if delta_packs:
                    frow.packs += delta_packs
                    frow.save(update_fields=["packs"])
            else:
                old_frow.packs -= int(before["packs"])
                old_frow.save(update_fields=["packs"])
                new_frow, _ = Fin.objects.get_or_create(
                    officer_id=target.officer_id, material=_new_pack_key[0],
                    pack_size_kg=_new_pack_key[1])
                new_frow.packs += int(target.packs)
                new_frow.save(update_fields=["packs"])
            updates["powder_used_kg"] = new_used
            updates["review_status"] = "normal"
        elif c.resource == "distributions" and "qty_given" in fields_in:
            delta_given = int(target.qty_given) - int(before["qty_given"])
            if delta_given:
                from .stage2 import staff_packs, insufficient
                held = staff_packs(target.recorded_by_id,
                                   target.material_type, Decimal("10"))
                if delta_given > held:
                    _e = insufficient(held, delta_given, "packs")
                    return err(_e.status, _e.code, _e.message, _e.fields)
                Stock = _model("bag_stock.SalesManagerStock")
                row, _ = Stock.objects.get_or_create(
                    officer_id=target.recorded_by_id,
                    material=target.material_type,
                    pack_size_kg=Decimal("10"))
                row.packs = max(0, row.packs - delta_given)
                row.save(update_fields=["packs"])
        # Queryset update: several lane models guard save() against edits;
        # an MD-approved correction is the sanctioned edit path.
        from django.db import IntegrityError as _IE
        try:
            with transaction.atomic():
                type(target).objects.filter(pk=target.pk).update(**updates)
        except _IE:
            return err(422, "validation_failed",
                       "That change conflicts with records already "
                       "accounted for. Check the figures.",
                       {"fields": ["Check the figures."]})
        c.old_values = old
        c.new_values = {k: str(v) for k, v in updates.items()}
        c.status = "applied"
        c.applied_by_id = user.pk
        c.applied_at = timezone.now()
        c.save()
        return ok(_correction_out(c, role, user))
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
    if path == "/api/v1/opening-balances/":
        from .stage2 import opening_balances
        return opening_balances(request, ep, user, role, data,
                                params.get("id"))
    if path == "/api/v1/staff-inventories/":
        return staff_inventories(request, ep, user, role, data,
                                 params.get("id"))
    if path.startswith("/api/v1/custody/") or path.endswith("/view-as/"):
        return custody_view(request, ep, user, role, data, params.get("id"))
    if path.startswith("/api/v1/bran/collections") or \
            path.startswith("/api/v1/bran-collections"):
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
