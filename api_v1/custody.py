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
DIRECT_SALE_STATUSES = ("completed", "confirmed")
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
    from .request_cache import memo as _memo
    return _memo(("bran_balance", material),
                 lambda: _bran_balance_impl(material))


def _bran_balance_impl(material=None):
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
        # Shortage-closed bran is missing for good: it never returns
        # to the balance (Sarah 2026-12-29).
        shortage = BranCollection.objects.filter(
            material=mat, status__in=("closed_with_shortage",
                                             "shortage_waiting_md")).aggregate(
            n=Sum("shortage_qty"))["n"] or 0
        out[mat] = received - sold + opening - shortage
    return out


def _bran_out(c, user=None, role=None):
    from .serializers import plain_label
    uid = getattr(user, "pk", user)
    if c.status in ("pending_gm", "partial"):
        waiting = role == "gm" and uid != c.recorded_by_id
        viewer = "waiting" if waiting else "pending"
        label = "Waiting for your decision" if waiting else "Pending"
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
            "unit_price": money_str(c.unit_price) if getattr(c, "unit_price", None) is not None else None,
            "price_per_bag": money_str(c.unit_price) if getattr(c, "unit_price", None) is not None else None,
            "price_per_sack": money_str(c.unit_price) if getattr(c, "unit_price", None) is not None else None,
            "total_amount": money_str(c.total_amount) if getattr(c, "total_amount", None) is not None else None,
            "total": money_str(c.total_amount) if getattr(c, "total_amount", None) is not None else None,
            "balance": (money_str(c.total_amount - (c.amount_paid or Decimal("0")))
                        if getattr(c, "total_amount", None) is not None else None),
            "record_type": "bran-collections",
            "recorded_by_name": _name_of(c.recorded_by_id) if "_name_of" in globals() else "",
            "confirmed_by_name": _name_of(c.confirmed_by_id) if "_name_of" in globals() else "",
            "payment_status": c.payment_status or None,
            "payment_status_label": (plain_label(c.payment_status)
                                     if c.payment_status else None),
            "payment_method": c.payment_method or None,
            "payment_method_label": (plain_label(c.payment_method)
                                     if c.payment_method else None),
            "bran_sale_id": c.bran_sale_id, "over_balance": c.over_balance,
            "confirmed_bags": c.confirmed_bags,
            "received_bags": c.confirmed_bags,
            "remaining_bags": c.bags - (c.confirmed_bags or 0)
            - (c.shortage_qty or 0),
            "shortage_qty": c.shortage_qty,
            "shortage_confirmed": bool(
                (c.shortage_qty or 0) > 0
                and c.status in ("closed_with_shortage", "shortage_waiting_md")),
            "shortage_quantity": (c.shortage_qty or 0) if (
                (c.shortage_qty or 0) > 0 and c.status in (
                    "closed_with_shortage", "shortage_waiting_md")) else 0,
            "missing_quantity": (c.shortage_qty or 0) if (
                (c.shortage_qty or 0) > 0 and c.status in (
                    "closed_with_shortage", "shortage_waiting_md")) else 0,
            "shortage_status": (c.status if (c.shortage_qty or 0) > 0
                                and c.status in (
                                    "closed_with_shortage",
                                    "shortage_waiting_md") else None),
            "shortage_waiting_md": bool(
                (c.shortage_qty or 0) > 0
                and c.status == "shortage_waiting_md"),
            "md_decision_required": bool(
                (c.shortage_qty or 0) > 0
                and c.status == "shortage_waiting_md"),
            "shortage_reason": c.shortage_reason,
            "shortage_by": c.shortage_by_id,
            "shortage_by_name": c.shortage_by_name,
            "version": c.version, "edit_history": c.edit_history,
            "receipt_number": f"BRN-{c.pk}",
            "sender_name": "", "quantity": c.bags, "unit": "bags",
            "unit_label": "bags",
            "quantity_label": f"{c.bags} bags",
            "remaining_quantity": c.bags - (c.confirmed_bags or 0)
            - (c.shortage_qty or 0),
            "remaining_quantity_label": (
                f"{c.bags - (c.confirmed_bags or 0) - (c.shortage_qty or 0)}"
                " bags"),
            "needs_action": bool(
                c.status in ("pending_gm", "partial")
                and role == "gm" and uid != c.recorded_by_id),
            "action_label": ("Accept" if c.status in (
                "pending_gm", "partial") and role == "gm"
                and uid != c.recorded_by_id else None),
            "actions": ([{"action": "accept", "label": "Accept",
                          "endpoint": f"/api/v1/bran/collections/{c.pk}/confirm/"},
                         {"action": "part_accept",
                          "label": "Part accept",
                          "endpoint": f"/api/v1/bran/collections/{c.pk}/confirm/"},
                         {"action": "reject", "label": "Reject",
                          "endpoint": f"/api/v1/bran/collections/{c.pk}/reject/"}]
                        if c.status in ("pending_gm", "partial")
                        and role == "gm"
                        and uid != c.recorded_by_id else []),
            "available_actions": (["accept", "part_accept", "reject"]
                                  if c.status in ("pending_gm", "partial")
                                  and role == "gm"
                                  and uid != c.recorded_by_id else []),
            "can_accept": bool(c.status in ("pending_gm", "partial")
                               and role == "gm"
                               and uid != c.recorded_by_id),
            "can_part_accept": bool(c.status in ("pending_gm", "partial")
                                    and role == "gm"
                                    and uid != c.recorded_by_id),
            "can_reject": bool(c.status in ("pending_gm", "partial")
                               and role == "gm"
                               and uid != c.recorded_by_id),
            "next_actor_role": ("gm" if c.status in (
                "pending_gm", "partial") else None),
            "rejection_reason": c.rejection_reason,
            "note": c.note,
            "created_at": c.created_at.isoformat() if c.created_at else None}

def reverse_bran_collection(pid, reason, user):
    """Actual bran reversal, only after MD approval."""
    from . import enforcement as _E
    c = BranCollection.objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if c is None:
        raise _E.ApiError(404, "not_found", "Bran collection not found.")
    with transaction.atomic():
        c = BranCollection.objects.select_for_update().get(pk=c.pk)
        if c.status not in ("confirmed", "partial",
                            "closed_with_shortage"):
            raise _E.ApiError(
                409, "invalid_transition",
                f"This bran collection is {c.status}; only a confirmed "
                "collection can be reversed.")
        Sale = _model("production.BrandSale")
        Sale.objects.filter(
            notes__startswith=f"Bran collection #{c.pk};").delete()
        from .models import BranPayment
        BranPayment.objects.filter(collection_id=c.pk).delete()
        history = list(c.edit_history or [])
        history.append({"action": "reverse_acceptance",
                        "reason": reason, "by": user.pk,
                        "by_name": getattr(user, "full_name", "") or "",
                        "at": timezone.now().isoformat()})
        c.edit_history = history
        c.version = int(c.version or 1) + 1
        c.status = "rejected"
        c.rejection_reason = reason[:500]
        c.confirmed_bags = 0
        c.shortage_qty = 0
        c.amount_paid = Decimal("0")
        c.bran_sale_id = None
        c.save()
    recorder = A.user_model().objects.filter(pk=c.recorded_by_id).first()
    _notify("bran_decided", actor=user, sender=recorder,
            receiver=recorder,
            extra_users=(recorder,) if recorder else (),
            reference=f"api:bran_collection:{c.pk}",
            dedupe_suffix="reverse_acceptance",
            payload={"resource": "bran-collections", "record_id": c.pk,
                     "reason": reason, "action": "reverse_acceptance"})
    return c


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
        if not phone:
            fields["customer_phone"] = ["Enter the customer's phone number."]
        from .handover_ops import whole_qty as _wq
        from . import enforcement as _E0
        try:
            bags = _wq(bags, "bags")
            if bags <= 0:
                raise ValueError
        except (_E0.ApiError, TypeError, ValueError):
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
        _unit = dec(data.get("unit_price", data.get("price_per_bag")))
        _total = dec(data.get("total_amount", data.get("total")))
        if _total is None and _unit is not None:
            _total = _unit * bags
        if _unit is None and _total is not None and bags:
            _unit = _total / bags
        c = BranCollection.objects.create(
            material=material, customer_name=name, customer_phone=phone,
            bags=bags, recorded_by_id=user.pk,
            unit_price=_unit, total_amount=_total,
            note=str(data.get("note") or "")[:500])
        _notify("bran_confirm_needed", actor=user, sender=user, receiver=None,
                reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix="pending_gm",
                payload={"resource": "bran-collections", "record_id": c.pk, "material": material, "bags": bags})
        out = _bran_out(c, user, role)
        out["bran_balance"] = bran_balance()
        from .balances import bran_balances as _brows
        out["balances"] = list(_brows().values())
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
        from .balances import bran_balances as _brows
        out["balances"] = list(_brows().values())
        from .balances import bran_balances as _brows
        out["balances"] = list(_brows().values())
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
        # Part-confirm bags + shortage closure (Sarah 11-19): entry
        # type is about bags here; payment_status stays about money.
        from .handover_ops import validate_entry, whole_qty
        from . import enforcement as _E
        _bag_data = {k: v for k, v in data.items()
                     if k not in ("payment_status", "payment_type")}
        _raw_bags = next((data[k] for k in (
            "confirmed_bags", "received_bags", "received_qty", "bags_qty")
            if data.get(k) not in (None, "")), None)
        # Total price: stored at collection, or entered by the GM at
        # confirm (no bran price config; never invented). Validation
        # is cumulative across part confirmations.
        _entered_total = dec(data.get("total_amount",
                                      data.get("expected_total",
                                               data.get("total"))))
        _entered_unit = dec(data.get("unit_price",
                                     data.get("price_per_bag")))
        if _entered_total is None and _entered_unit is not None:
            _entered_total = _entered_unit * c.bags
        _expected_total = (c.total_amount if getattr(
            c, "total_amount", None) is not None else _entered_total)
        if _expected_total is None or _expected_total <= 0:
            # No total recorded and none entered: amount_paid
            # would be uncapped and full/partial meaningless.
            return err(422, "validation_failed",
                       "Enter the total for this bran sale.",
                       {"total_amount": [
                           "Total not recorded. Enter the total "
                           "or price per bag."]})
        if True:
            _already_paid = c.amount_paid or Decimal("0")
            _cumulative = _already_paid + amount
            if _cumulative > _expected_total:
                return err(422, "validation_failed", "Check the fields.",
                           {"amount_paid": ["More than the total."]})
            if pay_status == "full" and _cumulative != _expected_total:
                return err(422, "validation_failed",
                           "This is partial, not full.",
                           {"payment_status": ["This is partial, not full."]})
            if pay_status == "partial" and _cumulative == _expected_total:
                return err(422, "validation_failed",
                           "This is full, not partial.",
                           {"payment_status": ["This is full, not partial."]})
        with transaction.atomic():
            c = BranCollection.objects.select_for_update().get(pk=c.pk)
            if c.status not in ("pending_gm", "partial"):
                return err(409, "already_confirmed",
                           f"This bran collection is already {c.status}.")
            _remaining = c.bags - (c.confirmed_bags or 0) \
                - (c.shortage_qty or 0)
            try:
                _qty = _remaining if _raw_bags is None else whole_qty(
                    _raw_bags, "confirmed_bags")
                _entry, _shortage = validate_entry(
                    _remaining, _qty, _bag_data, goods=True,
                    field="confirmed_bags")
            except _E.ApiError as e:
                return err(e.status, e.code, e.message, e.fields)
            _shortage = int(_shortage)
            balance_before = bran_balance(c.material)[c.material]
            over = (_qty + _shortage) > balance_before
            if over:
                from .stage2 import insufficient
                _e = insufficient(balance_before, _qty + _shortage,
                                  f"bran {c.material} bags")
                return err(_e.status, _e.code, _e.message, _e.fields)
            Sale = _model("production.BrandSale")
            sale = None
            if _qty:
                sale = Sale.objects.create(
                    date=date.today(), material_type=c.material,
                    qty_sacks=_qty, buyer_name=c.customer_name,
                    price_per_sack=(amount / _qty).quantize(Decimal("0.01"))
                    if _qty else Decimal("0"),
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
            c.confirmed_bags = (c.confirmed_bags or 0) + _qty
            if _shortage:
                c.shortage_qty = (c.shortage_qty or 0) + _shortage
                c.shortage_reason = str(
                    data.get("shortage_reason") or data.get("reason")
                    or "")[:500]
                c.shortage_by_id = user.pk
                c.shortage_by_name = getattr(user, "full_name", "") or ""
                c.shortage_at = timezone.now()
                c.status = "shortage_waiting_md"
            elif c.confirmed_bags >= c.bags:
                c.status = "confirmed"
            else:
                c.status = "partial"
            c.confirmed_by_id = user.pk
            c.confirmed_at = timezone.now()
            if _expected_total is not None:
                c.total_amount = _expected_total
                if c.bags:
                    c.unit_price = (_expected_total / c.bags).quantize(
                        Decimal("0.01"))
            c.amount_paid = (c.amount_paid or Decimal("0")) + amount
            c.payment_status = pay_status
            c.payment_method = method_pay
            c.bran_sale_id = sale.pk if sale else c.bran_sale_id
            c.over_balance = over
            c.save()
        recorder = A.user_model().objects.filter(pk=c.recorded_by_id).first()
        _notify("bran_decided", actor=user, sender=recorder, receiver=recorder,
                extra_users=(recorder,) if recorder else (),
                
                reference=f"api:bran_collection:{c.pk}",
                dedupe_suffix=(f"shortage_waiting_md:{c.shortage_at.isoformat() if c.shortage_at else c.pk}"
                               if c.status == "shortage_waiting_md"
                               else "confirmed_over" if over
                               else f"confirmed:{c.confirmed_bags}"),
                payload={"resource": "bran-collections", "record_id": c.pk, "material": c.material, "bags": c.bags,
                         "over_balance": over})
        if over:
            _notify("needs_review", actor=user, sender=recorder,
                    receiver=recorder, extra_roles=("md",),
                    reference=f"api:bran_collection:{c.pk}",
                    dedupe_suffix="over_balance",
                    payload={"resource": "bran-collections", "record_id": c.pk, "material": c.material, "bags": c.bags,
                             "bran_balance_before": balance_before})
        if c.status == "shortage_waiting_md":
            _notify("needs_review", actor=user, sender=recorder,
                    receiver=recorder, extra_roles=("md",),
                    reference=f"api:bran_collection:{c.pk}",
                    dedupe_suffix=f"shortage_waiting_md:{c.shortage_at.isoformat() if c.shortage_at else c.pk}",
                    payload={"resource": "bran-collections",
                             "record_id": c.pk, "material": c.material,
                             "shortage_qty": c.shortage_qty,
                             "shortage_reason": c.shortage_reason,
                             "responsible": c.shortage_by_name,
                             "status": "shortage_waiting_md",
                             "status_label": "Shortage: waiting for MD",
                             "action_label": "Review"})
        out = _bran_out(c, user, role)
        out["bran_balance"] = bran_balance()
        from .balances import bran_balances as _brows, gm_money_pools
        out["balances"] = list(_brows().values())
        # Customer-paid bran money is now in the GM's hand
        # (bran pool), part of money in hand and owed GM part.
        _bran_pool = gm_money_pools(user)["bran_money"]
        out["bran_money"] = _bran_pool["available"]
        out["bran_money_available"] = _bran_pool["available"]
        out["bran_money_pending"] = _bran_pool["pending"]
        out["bran_money_total"] = _bran_pool["total"]
        out["bran_not_yet_sent_to_md"] = _bran_pool["available"]
        out["flagged_for_md"] = bool(
            over or c.status in ("closed_with_shortage", "shortage_waiting_md"))
        return ok(out)
    if path in ("/api/v1/bran/collections/{id}/edit/",
                "/api/v1/bran/collections/{id}/",
                "/api/v1/bran-collections/{id}/") and method == "PATCH":
        from .handover_ops import edit_pending
        from . import enforcement as _E
        try:
            c = edit_pending("bran-collections", pid, data, user, role)
        except _E.ApiError as e:
            return err(e.status, e.code, e.message, e.fields)
        out = _bran_out(c, user, role)
        out["bran_balance"] = bran_balance()
        from .balances import bran_balances as _brows
        out["balances"] = list(_brows().values())
        return ok(out)
    if path in ("/api/v1/bran/collections/{id}/reverse/",
                "/api/v1/bran/collections/{id}/reverse-reject/",
                "/api/v1/bran-collections/{id}/reverse-reject/") \
            and method == "POST":
        # Reverse acceptance waits for the MD: nothing moves yet.
        if role != "gm":
            return err(403, "forbidden_role",
                       "Only the General Manager reverses bran collections.")
        reason = str(data.get("reason") or data.get("note") or "").strip()
        if not reason:
            return err(422, "reason_required",
                       "Write the reason for reversing.",
                       {"reason": ["Reason is required."]})
        c = BranCollection.objects.filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if c is None:
            return err(404, "not_found", "Bran collection not found.")
        if c.status not in ("confirmed", "partial",
                            "closed_with_shortage"):
            return err(409, "invalid_transition",
                       f"This bran collection is {c.status}; only a "
                       "confirmed collection can be reversed.")
        from .contract_b import request_reverse
        req, _created = request_reverse("bran-collections", c.pk,
                                        reason, user)
        out = _bran_out(c, user, role)
        out["reverse_request_id"] = req.pk
        out["reverse_status"] = "waiting_for_md"
        out["status_label"] = "Reverse waiting for MD"
        out["message"] = ("Reverse request sent. Nothing moves until "
                          "the Managing Director approves.")
        out["bran_balance"] = bran_balance()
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
            if c.status not in ("pending_gm", "partial"):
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
        from .balances import bran_balances as _brows
        out["balances"] = list(_brows().values())
        return ok(out)
    return err(404, "not_found", "Not found.")


# -------------------------------------------------------------- custody ----
def _balance(key, label, material, unit, quantity, pack_size_kg=None,
             pending=0, incoming=0):
    from .balances import balance_row
    return balance_row(key, label, material, unit, quantity,
                       pending=pending, incoming=incoming,
                       pack_size_kg=pack_size_kg)


def money_in_hand(user, role):
    from .request_cache import memo as _memo
    return _memo(("money_in_hand", getattr(user, "pk", None), role),
                 lambda: _money_in_hand_impl(user, role))


def _money_in_hand_impl(user, role):
    """Expected company money physically with this person.

    Owner 2026-12-25: commission is retained by the seller at sale, so a
    sales manager accumulates expected_company_amount per pack sold and
    sends that to the GM.
    Owner 2026-12-26: sending only queues a handover — money remains in
    the sender's custody until the receiver accepts it (records a
    receipt). So the sender is deducted only by receipts recorded
    against their handovers, never by a pending send; a rejected/
    returned handover leaves the money with the sender.
    GM: receipts from sales managers + bran cash + direct-sale money
    received - money the MD has accepted from him. Website legacy
    sends count the same way: a confirmed SM payment has left the
    SM and reached the GM; a confirmed GM remittance has left
    the GM.
    """
    Sale = _model("commerce.ReportedSale")
    Receipt = _model("commerce.MoneyHandoverReceipt")

    def accepted_from(sender_id):
        return Receipt.objects.filter(
            handover__sender_id=sender_id).exclude(
            corrections__status="approved").aggregate(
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
        from .balances import legacy_sm_confirmed
        expected = dec(expected) + dec(team_expected_total(user.pk))
        return expected - accepted_from(user.pk) \
            - legacy_sm_confirmed(sm_id=user.pk) + opening_money
    if role in ("gm", "md"):
        received = Receipt.objects.filter(actor_id=user.pk).exclude(
            corrections__status="approved").aggregate(
            n=Sum("amount"))["n"] or Decimal("0")
        total = received - accepted_from(user.pk)
        if role == "gm":
            from .balances import legacy_gm_confirmed, \
                legacy_sm_confirmed
            total += legacy_sm_confirmed() \
                - legacy_gm_confirmed(gm_id=user.pk)
        if role == "gm":
            BrandSale = _model("production.BrandSale")
            bran_received = (
                BrandSale.objects.filter(recorded_by_id=user.pk).aggregate(
                    n=Sum("amount_cash"))["n"] or Decimal("0")) + (
                BrandSale.objects.filter(recorded_by_id=user.pk).aggregate(
                    n=Sum("amount_transfer"))["n"] or Decimal("0"))
            direct_received = sum(
                (direct_sales_money(m, user) for m in MATERIALS),
                Decimal("0"))
            total += bran_received + direct_received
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


def commission_by_material(user, role=None):
    from .request_cache import memo as _memo
    return _memo(("commission_by_material",getattr(user,"pk",None),role), lambda: _commission_by_material_impl(user, role))


def _commission_by_material_impl(user, role=None):
    """Retained commission split maize/wheat (Sarah 2026-12-29c 11).
    Own reported sales + team results, each by its own material;
    the pair sums to commission_retained_total."""
    out = {m: Decimal("0") for m in MATERIALS}
    role = role or A.role_of(user)
    if role != "sales_manager":
        return out
    Sale = _model("commerce.ReportedSale")
    for m in MATERIALS:
        out[m] += dec(Sale.objects.filter(
            recorded_by_id=user.pk, material=m).aggregate(
            n=Sum("commission_amount"))["n"], Decimal("0"))
    Result = _model("sales.SalesResult")
    for m in MATERIALS:
        out[m] += dec(Result.objects.filter(
            recorded_by_id=user.pk, material_type=m,
            is_corrected=False).aggregate(
            n=Sum("commission_amount"))["n"], Decimal("0"))
    return out


# ------------------------------------------- MD / GM money dashboards ----
# Owner 2026-12-25: MD dashboard is money only (direct sales, manager
# sales, total sold, expected money from goods given out of the stores,
# per wheat/maize). GM dashboard is only his direct-sales money, manager
# money sent to him awaiting send to MD, and goods packs in hand.
def _agg(qs, field):
    return qs.aggregate(n=Sum(field))["n"] or Decimal("0")


def direct_sales_money(material, user=None):
    """Direct-sale money actually received (cash + transfer +
    follow-up payments), per material. Unpaid balance is outstanding,
    never money in the GM's hands."""
    from .request_cache import memo as _memo
    return _memo(("direct_sales_money", material,
                  getattr(user, "pk", None)),
                 lambda: _direct_sales_money_impl(material, user))


def _direct_sales_money_impl(material, user=None):
    Direct = _model("sales.DirectSalePayment")
    qs = Direct.objects.filter(
        material_type=material,
        status__in=DIRECT_SALE_STATUSES)
    if user is not None:
        qs = qs.filter(recorded_by_id=user.pk)
    received = dec(_agg(qs, "amount_received_cash")) + dec(
        _agg(qs, "amount_received_transfer"))
    Follow = _model("sales.DirectSaleFollowUpPayment")
    if Follow is not None:
        fqs = Follow.objects.filter(
            sale__material_type=material,
            sale__status__in=DIRECT_SALE_STATUSES)
        if user is not None:
            fqs = fqs.filter(sale__recorded_by_id=user.pk)
        received += dec(fqs.aggregate(n=Sum("amount"))["n"] or Decimal("0"))
    return received


def manager_sales_money(material):
    """Expected company money from SM sales (own + team), per material."""
    from .request_cache import memo as _memo
    return _memo(("manager_sales_money", material),
                 lambda: _manager_sales_money_impl(material))


def _manager_sales_money_impl(material):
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
        last = (Direct.objects.filter(
                material_type=material,
                status__in=DIRECT_SALE_STATUSES)
                .order_by("-date", "-id").first())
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
                .exclude(corrections__status="approved")
                .select_related("handover"))
    from .team_sales import sold_money_by_material
    # (sender, amount) pairs: MoneyHandover receipts plus website
    # SM payments the GM confirmed -- same movement, same pool.
    pairs = [(r.handover.sender_id, dec(r.amount)) for r in receipts]
    LegacyPay = _model("sales.SalesManagerPayment")
    if LegacyPay is not None:
        for row in LegacyPay.objects.filter(status="confirmed"):
            pairs.append((row.sales_manager_id,
                          dec(row.amount_cash)
                          + dec(row.amount_transfer)))
    for sender_id, amount in pairs:
        # Own + team sold mix (team money is SM money too).
        mix = sold_money_by_material(sender_id)
        pool = sum(mix.values())
        for m in MATERIALS:
            share = (mix[m] / pool) if pool > 0 else Decimal("0.5")
            received[m] += amount * share
    received_total = sum(received.values())
    direct_total = sum(direct_sales_money(m, gm) for m in MATERIALS)
    BrandSale = _model("production.BrandSale")
    bran_cash = _agg(BrandSale.objects.filter(recorded_by_id=gm.pk),
                     "amount_cash") \
        + _agg(BrandSale.objects.filter(recorded_by_id=gm.pk),
               "amount_transfer")
    cash_pool = received_total + direct_total + bran_cash
    # Pending GM->MD sends stay in the GM's custody until the MD
    # accepts (records a receipt); only accepted money leaves the pool.
    _sent_qs = Receipt.objects.filter(
        handover__sender_id=gm.pk, handover__route="gm_to_md").exclude(
        corrections__status="approved")
    # Sends recorded from the sales-manager pool deduct only there;
    # legacy sends with no source are attributed across the whole
    # cash pool in proportion (pre-2026-12-29 behaviour).
    manager_sent = _agg(_sent_qs.filter(
        handover__source="sales_manager_money"), "amount")
    legacy_sent = _agg(_sent_qs.filter(handover__source=""), "amount")
    if legacy_sent and cash_pool > 0:
        manager_sent += legacy_sent * received_total / cash_pool
    held = {}
    for m in MATERIALS:
        share = (received[m] / received_total
                 if received_total > 0 else Decimal("0"))
        held[m] = received[m] - manager_sent * share  # never clamped
    return held, received, manager_sent


def manager_money_held(gm):
    return _manager_money_allocation(gm)[0]


def manager_gross_money(material):
    """Gross sold value SM/team (before retained commission)."""
    Sale = _model("commerce.ReportedSale")
    Result = _model("sales.SalesResult")
    return dec(_agg(Sale.objects.filter(material=material), "total")) \
        + dec(_agg(Result.objects.filter(
            material_type=material, is_corrected=False), "gross_value"))


def direct_gross_money(material):
    """Gross sold value of completed/confirmed direct sales."""
    Direct = _model("sales.DirectSalePayment")
    return dec(_agg(Direct.objects.filter(
        material_type=material, status__in=DIRECT_SALE_STATUSES),
        "total_sale_value"))


def _md_channel_money():
    """MD Direct/Manager/Total on ONE basis (2026-12-30g): net
    still held for the MD.

    direct net  = direct money collected (cash+transfer+follow-ups
                  on completed/confirmed sales) - MD-accepted
                  direct_sales sends
    manager net = expected company money from SM/team sales
                  - MD-accepted sales_manager_money sends
    Legacy GM->MD sends with no source are allocated across the
    two channels by their collected/expected mix, then by
    material mix inside each channel. Pending GM->MD sends stay
    inside net total as Pending. gross_sold is kept as its own
    field (sold-to-date value), never mixed into total."""
    Receipt = _model("commerce.MoneyHandoverReceipt")
    Handover = _model("commerce.MoneyHandover")
    from .balances import money_pending as _money_pending

    def accepted(source):
        total = dec(_agg(Receipt.objects.filter(
            handover__route="gm_to_md",
            handover__source=source).exclude(
            corrections__status="approved"), "amount"))
        if source == "direct_sales":
            # Website GM remittances are direct-source sends.
            from .balances import legacy_gm_confirmed
            total += legacy_gm_confirmed()
        return total

    def pending_sent(source):
        # Pending GM->MD sends by source (sender is whoever holds
        # the GM role; sum over all such handovers).
        total = Decimal("0")
        for h in Handover.objects.filter(
                route="gm_to_md", source=source,
                status__in=("pending", "review")):
            confirmed = dec(_agg(Receipt.objects.filter(
                handover_id=h.pk).exclude(
                corrections__status="approved"), "amount"))
            total += dec(h.amount) - confirmed
        if source == "direct_sales":
            from .balances import legacy_gm_pending
            total += legacy_gm_pending()
        return total

    collected = {m: direct_sales_money(m) for m in MATERIALS}
    expected = {m: manager_sales_money(m) for m in MATERIALS}
    gross = {
        "direct": {m: direct_gross_money(m) for m in MATERIALS},
        "manager": {m: manager_gross_money(m) for m in MATERIALS},
    }
    # One source (Sarah 2027-01-01, all figures): MD Direct is
    # exactly the current GM's direct cards (Available + Pending);
    # MD Manager is Sales Manager sold money not yet sent to the
    # GM (owed source) plus the GM's manager cards. All-history
    # collected/expected sums let huge legacy records recorded
    # under other accounts inflate MD Money while the GM cards
    # showed the small money actually in hand. Gross sold stays
    # its own field. No GM holder: fall back to the history sums.
    from .balances import gm_money_pools as _pools_fn
    try:
        from .role_management import effective_holder as _holder
        _gm, _is_cover, _conflicts = _holder("gm")
    except Exception:
        _gm = None
    if _gm is not None:
        _pools = _pools_fn(_gm)
        # SM sold money not yet sent to the GM: the owed source's
        # own formula (expected own+team + SM opening - GM-
        # confirmed receipts), so it holds even with duplicate/
        # vacant SM holders, where no single money_in_hand exists.
        from .balances import legacy_sm_confirmed, \
            officer_ids_for_role
        _confirmed = dec(_agg(
            Receipt.objects.filter(
                handover__route="sales_to_gm").exclude(
                corrections__status="approved"), "amount")) \
            + dec(legacy_sm_confirmed())
        _opening = dec(_agg(
            _model("api_v1.OpeningBalance").objects.filter(
                staff_id__in=officer_ids_for_role("sales_manager"),
                balance_type="money"), "delta"))
        _sm_sold_not_sent = sum(expected.values(), Decimal("0")) \
            + _opening - _confirmed
        _direct_collected = {
            m: direct_sales_money(m, _gm) for m in MATERIALS}
        net_total = {
            "direct": dec(_pools["direct_sales"]["total"]),
            "manager": dec(_sm_sold_not_sent)
            + dec(_pools["sales_manager_money"]["total"]),
        }
        pending_total = {
            "direct": dec(_pools["direct_sales"]["pending"]),
            "manager": dec(_pools["sales_manager_money"]["pending"]),
        }
        received_total = {
            "direct": dec(_pools["direct_sales"]["sent_to_md"]),
            "manager": sum(expected.values(), Decimal("0"))
            - net_total["manager"],
        }
        base = {"direct": _direct_collected, "manager": expected}
    else:
        base = {"direct": collected, "manager": expected}
        channel_total = {k: sum(v.values(), Decimal("0"))
                         for k, v in base.items()}
        pool = sum(channel_total.values(), Decimal("0"))
        legacy_accepted = accepted("")
        legacy_pending = pending_sent("")
        net_total, pending_total, received_total = {}, {}, {}
        for channel, source in (("direct", "direct_sales"),
                                ("manager", "sales_manager_money")):
            share = (channel_total[channel] / pool
                     if pool > 0 else Decimal("0"))
            received_total[channel] = accepted(source) \
                + legacy_accepted * share
            pending_total[channel] = pending_sent(source) \
                + legacy_pending * share
            net_total[channel] = channel_total[channel] \
                - received_total[channel]
    out = {}
    for channel in ("direct", "manager"):
        channel_base = sum(base[channel].values(), Decimal("0"))
        out[channel] = {}
        for mat in MATERIALS:
            if channel_base > 0:
                mat_share = base[channel][mat] / channel_base
            else:
                # Pool balance with no material history (opening
                # money): carry it on maize so cards sum to total.
                mat_share = Decimal("1") if mat == "maize" \
                    else Decimal("0")
            out[channel][mat] = {
                "gross_sold": gross[channel][mat],
                "collected_or_expected": base[channel][mat],
                "received_by_md": received_total[channel] * mat_share,
                "pending": pending_total[channel] * mat_share,
                "net_held": net_total[channel] * mat_share,
            }
    return out


def md_balances(md=None):
    """MD money rows: total = net still held for the MD (see
    _md_channel_money); gross_sold = sold-to-date value. Labels
    stay two words for the cards; basis/caption carry the meaning."""
    rows = []
    channels = _md_channel_money()
    for mat in MATERIALS:
        direct = channels["direct"][mat]
        manager = channels["manager"][mat]
        for key, label, info, caption in (
                ("direct_sales", "Direct", direct,
                 "Direct money collected, still held for MD"),
                ("manager_sales", "Manager", manager,
                 "Manager expected money, still held for MD"),
                ("total_sales", "Total", None,
                 "Direct + Manager money still held for MD")):
            if info is None:
                info = {
                    "gross_sold": direct["gross_sold"]
                    + manager["gross_sold"],
                    "collected_or_expected":
                        direct["collected_or_expected"]
                        + manager["collected_or_expected"],
                    "received_by_md": direct["received_by_md"]
                    + manager["received_by_md"],
                    "pending": direct["pending"] + manager["pending"],
                    "net_held": direct["net_held"]
                    + manager["net_held"],
                }
            row = _balance(f"{key}_{mat}", f"{label} {mat.title()}",
                           mat, "naira", info["net_held"],
                           pending=info["pending"])
            row.update({
                "gross_sold": num(info["gross_sold"]),
                "still_held": num(info["net_held"]),
                "net_held": num(info["net_held"]),
                "received_by_md": num(info["received_by_md"]),
                "collected_or_expected": num(
                    info["collected_or_expected"]),
                "basis": "net_held",
                "caption": caption,
                "basis_note": (
                    "Total is net still held for the MD; "
                    "gross_sold is the sold-to-date value."),
            })
            rows.append(row)
        rows.append(_balance(f"expected_goods_{mat}",
                             f"Expected {mat.title()}", mat, "naira",
                             expected_goods_money(mat)))
    order = {"direct_sales": 0, "manager_sales": 1, "total_sales": 2,
             "expected_goods": 3}
    rows.sort(key=lambda b: (order[b["key"].rsplit("_", 1)[0]],
                             MATERIALS.index(b["material"])))
    if md is not None:
        from .balances import sales_manager_rows
        rows.extend(sales_manager_rows())
        from .balances import money_incoming as _mi
        rows.append(_balance(
            "money_in_hand", "Money Held", None, "naira",
            money_in_hand(md, "md"), pending=_mi(md.pk)))
    return rows

def gm_balances(gm):
    held = manager_money_held(gm)
    Stock = _model("bag_stock.SalesManagerStock")
    from .balances import gm_money_pools
    pools = gm_money_pools(gm)
    rows = []
    _direct_gross = {m: dec(direct_sales_money(m, gm)) for m in MATERIALS}
    _dg_pool = sum(_direct_gross.values())
    for mat in MATERIALS:
        # No direct gross but a pool balance (opening money only):
        # carry it on the maize card so cards sum to the pool.
        _share = (_direct_gross[mat] / _dg_pool) if _dg_pool > 0 \
            else (Decimal("1") if mat == "maize" else Decimal("0"))
        _pool = pools["direct_sales"]
        # Total = money still held (Available + Pending); gross sold
        # and sent-to-MD stay as their own fields, so the detail
        # hero, maize/wheat tiles and Total tile add up.
        _held = dec(_pool["total"]) * _share
        _row = _balance(f"direct_sales_{mat}", f"Direct {mat.title()}",
                        mat, "naira", _held,
                        pending=dec(_pool["pending"]) * _share)
        _row["gross_sold"] = num(_direct_gross[mat])
        _row["still_held"] = num(_held)
        _row["sent_to_md"] = num(dec(_pool["sent_to_md"]) * _share)
        _row["source"] = "direct_sales"
        rows.append(_row)
    _held_pool = sum(held.values())
    for mat in MATERIALS:
        _share = (held[mat] / _held_pool) if _held_pool > 0 else Decimal("0")
        _pool = pools["sales_manager_money"]
        _row = _balance(f"manager_money_{mat}",
                        f"Manager {mat.title()}", mat, "naira", held[mat],
                        pending=dec(_pool["pending"]) * _share)
        _row["available"] = _row["available_quantity"] = num(
            held[mat] - dec(_pool["pending"]) * _share)
        _row["source"] = "sales_manager_money"
        rows.append(_row)
    GoodsH = _model("bag_stock.SalesGoodsHandover")
    for mat in MATERIALS:
        packs = Stock.objects.filter(officer_id=gm.pk, material=mat)\
            .aggregate(n=Sum("packs"))["n"] or 0
        pending = sum(
            max((h.packs or 0) - (h.received_packs or 0), 0)
            for h in GoodsH.objects.filter(
                sent_by_id=gm.pk, material=mat,
                status__in=("pending", "partial", "disputed")))
        # ONE company-packs card per material (Sarah 2027-01-02):
        # goods_{mat} and packs_in_hand were the same packs emitted
        # twice, so the GM dashboard showed duplicate packs cards.
        # Canonical key packs_in_hand; goods_{mat} kept as alias
        # inside the row for history/old screens, not a second card.
        _packs_row = _balance("packs_in_hand", f"Packs {mat.title()}",
                              mat, "packs", packs, pending=pending,
                              pack_size_kg=10)
        _packs_row["alias_keys"] = [f"goods_{mat}"]
        _packs_row["card_key"] = f"company_packs_{mat}"
        rows.append(_packs_row)
    _bran_pool = pools["bran_money"]
    _bran_row = _balance("bran_money", "Bran Money", None, "naira",
                         dec(_bran_pool["total"]),
                         pending=dec(_bran_pool["pending"]))
    _bran_row["available"] = _bran_row["available_quantity"] = num(
        dec(_bran_pool["available"]))
    _bran_row["source"] = "bran_money"
    rows.append(_bran_row)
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
    from .balances import legacy_sm_confirmed
    accepted = dec(_agg(Receipt.objects.filter(
        handover__sender_id=sm.pk), "amount")) \
        + legacy_sm_confirmed(sm_id=sm.pk)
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
    from .team_sales import team_goods_for_sm
    Stock = _model("bag_stock.SalesManagerStock")
    team = team_goods_for_sm(sm.pk)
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
    sold_held, sold_gross = sm_sold_money(sm)
    from .balances import money_pending as _money_pending
    _pending_total = _money_pending(sm.pk)
    _gross_pool = sum(sold_gross.values())
    for mat in MATERIALS:
        _share = (sold_gross[mat] / _gross_pool) if _gross_pool > 0 \
            else Decimal("0")
        # quantity/total = gross sold (never falls back to 0 after the
        # GM accepts); pending = sent waiting acceptance; available =
        # sold money still in hand to send.
        _accepted_mat = sold_gross[mat] - sold_held[mat]
        # Total = sold money still held (Available + Pending) so
        # every balance row adds up; cumulative gross is gross_sold.
        _row = _balance(
            f"sold_money_{mat}", f"Sold {mat.title()}", mat, "naira",
            sold_held[mat], pending=_pending_total * _share)
        _row["gross_sold"] = num(sold_gross[mat])
        _row["accepted_by_gm"] = num(_accepted_mat)
        _row["still_held"] = num(sold_held[mat])
        rows.append(_row)
    expected = sm_expected_goods_money(sm)
    for mat in MATERIALS:
        rows.append(_balance(f"expected_goods_{mat}",
                             f"Expected {mat.title()}", mat, "naira",
                             expected[mat]))
    from .balances import money_pending as _mp
    rows.append(_balance("money_in_hand", "Company Money", None, "naira",
                         money_in_hand(sm, "sales_manager"),
                         pending=_mp(sm.pk)))
    _comm = commission_by_material(sm, "sales_manager")
    for mat in MATERIALS:
        rows.append(_balance(f"commission_{mat}",
                             f"Commission {mat.title()}", mat, "naira",
                             _comm[mat]))
    rows.append(_balance("commission_retained", "Commission", None,
                         "naira",
                         commission_retained_total(sm, "sales_manager")))
    from .team_sales import team_goods_for_sm as _team_goods
    _team = _team_goods(sm.pk)
    for mat in MATERIALS:
        rows.append(_balance(
            f"team_packs_{mat}", f"Team {mat.title()}", mat, "packs",
            _team[mat], pending=_team[mat], pack_size_kg=10))
    return rows


def custody_history(target, limit=500, role_override=None):
    from .request_cache import memo as _memo
    return _memo(("custody_history",getattr(target,"pk",None),limit,role_override), lambda: _custody_history_impl(target, limit, role_override))


def _custody_history_impl(target, limit=500, role_override=None):
    """Real records performed by/for this staff, newest first.

    Each row carries resource + record_id so the app can open the full
    receipt for that record. Short two-word titles only.
    """
    items = []

    def add(kind, label, material, qty, unit, ref, when, on=None,
            balance_key=None, direction=None, resource=None, record_id=None,
            payment_method=None):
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
                      "payment_method": payment_method,
                      "method": payment_method,
                      "tender": payment_method,
                      "resource": resource, "record_id": record_id,
                      "date": (on or (when.date() if when else None)).isoformat()
                      if (on or when) else None,
                      "created_at": when.isoformat() if when else None,
                      "_sort": when})
        from .serializers import receipt_number_for as _rnf
        items[-1].update({
            "receipt_number": _rnf(resource, record_id),
            "staff_name": getattr(target, "full_name", "") or "",
            "action_label": label,
            "amount": (num(qty) if unit == "naira" else None),
            "target_resource": resource,
            "target_record_id": record_id,
            "target_route": (f"/api/v1/{resource}/{record_id}/"
                             if resource and record_id else None),
        })

    def mat(m):
        return (m or "").title()


    role = role_override or A.role_of(target)
    if role in ("md", "gm"):
        # Money-dashboard history only (owner 2026-12-25): rows keyed to
        # the MD/GM cards so tapping a card shows its records.
        Direct = _model("sales.DirectSalePayment")
        direct_qs = Direct.objects.filter(
            status__in=DIRECT_SALE_STATUSES)
        if role == "gm":
            direct_qs = direct_qs.filter(recorded_by_id=target.pk)
        for s_ in direct_qs[:500]:
            add("direct_sale_money", f"Direct {mat(s_.material_type)}",
                s_.material_type, s_.expected_company_amount, "naira",
                f"direct_sale:{s_.pk}", s_.created_at, s_.date,
                balance_key=f"direct_sales_{s_.material_type}",
                direction="in", resource="direct-sales", record_id=s_.pk,
                payment_method=("cash" if s_.amount_received_cash and not s_.amount_received_transfer else "transfer" if s_.amount_received_transfer and not s_.amount_received_cash else "mixed" if s_.amount_received_cash and s_.amount_received_transfer else None))
            if role == "md":
                add("total_sale_money", f"Total {mat(s_.material_type)}",
                    s_.material_type, s_.expected_company_amount, "naira",
                    f"direct_sale:{s_.pk}", s_.created_at, s_.date,
                    balance_key=f"total_sales_{s_.material_type}",
                    direction="in", resource="direct-sales",
                    record_id=s_.pk)
            if role == "gm":
                add("direct_sale_goods", f"Packs {mat(s_.material_type)}",
                    s_.material_type, s_.qty_sold, "packs",
                    f"direct_sale:{s_.pk}", s_.created_at, s_.date,
                    balance_key="packs_in_hand",
                    direction="out", resource="direct-sales",
                    record_id=s_.pk)
        if role == "md":
            Reported = _model("commerce.ReportedSale")
            for r in Reported.objects.all().order_by("-created_at")[:500]:
                add("manager_sale_money", f"Manager {mat(r.material)}",
                    r.material, r.expected_company_amount, "naira",
                    f"reported_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"manager_sales_{r.material}",
                    direction="in", resource="reported-sales",
                    record_id=r.pk, payment_method=r.payment_method or None)
                add("total_sale_money", f"Total {mat(r.material)}",
                    r.material, r.expected_company_amount, "naira",
                    f"reported_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"total_sales_{r.material}",
                    direction="in", resource="reported-sales",
                    record_id=r.pk, payment_method=r.payment_method or None)
            TeamResult = _model("sales.SalesResult")
            for r in TeamResult.objects.filter(is_corrected=False).order_by("-created_at")[:500]:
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
            for h in Goods.objects.filter(status__in=("received", "resolved")).select_related("recipient")[:500]:
                recip_role = A.role_of(h.recipient)
                if recip_role not in ("sales_manager", "gm"):
                    continue
                value = h.received_packs * _expected_pack_value(
                    recip_role, h.material, h.pack_size_kg)
                add("expected_goods", f"Expected {mat(h.material)}",
                    h.material, value, "naira",
                    f"sales_handover:{h.pk}", h.created_at, h.date,
                    balance_key=f"expected_goods_{h.material}",
                    direction="in", resource="sales-handovers",
                    record_id=h.pk)
        if role == "md":
            # Money actually received by MD + expected-goods sold out,
            # so MD history reconciles like other roles (29c 16).
            ReceiptM = _model("commerce.MoneyHandoverReceipt")
            for r in ReceiptM.objects.filter(
                    actor_id=target.pk).exclude(
                    corrections__status="approved").order_by(
                    "-created_at")[:500]:
                add("money_received_md", "Money Received", None,
                    r.amount, "naira",
                    f"money_handover:{r.handover_id}", r.created_at,
                    None, balance_key="money_received",
                    direction="in", resource="money-handovers",
                    record_id=r.handover_id)
            for r in Reported.objects.all().order_by("-created_at")[:500]:
                add("expected_goods_sold", f"Expected {mat(r.material)}",
                    r.material, r.expected_company_amount, "naira",
                    f"reported_sale:{r.pk}", r.created_at, r.date,
                    balance_key=f"expected_goods_{r.material}",
                    direction="out", resource="reported-sales",
                    record_id=r.pk)
            for s_ in direct_qs.order_by("-created_at")[:500]:
                add("expected_goods_sold",
                    f"Expected {mat(s_.material_type)}",
                    s_.material_type, s_.expected_company_amount,
                    "naira", f"direct_sale:{s_.pk}", s_.created_at,
                    s_.date,
                    balance_key=f"expected_goods_{s_.material_type}",
                    direction="out", resource="direct-sales",
                    record_id=s_.pk)
            _GoodsH = _model("bag_stock.SalesGoodsHandover")
            for h in _GoodsH.objects.filter(
                    received_packs__gt=0).order_by("-created_at")[:500]:
                add("goods_to_sales", f"Packs {mat(h.material)}",
                    h.material, h.received_packs, "packs",
                    f"sales_handover:{h.pk}", h.created_at, h.date,
                    balance_key="packs_in_hand", direction="in",
                    resource="sales-handovers", record_id=h.pk)
                add("goods_from_finished", f"Packs {mat(h.material)}",
                    h.material, h.received_packs, "packs",
                    f"sales_handover:{h.pk}", h.created_at, h.date,
                    balance_key="finished_store_packs",
                    direction="out", resource="sales-handovers",
                    record_id=h.pk)
            _Job = _model("bag_stock.CleaningJob")
            for j in _Job.objects.all().order_by("-created_at")[:500]:
                add("cleaning_sent", f"Cleaning {mat(j.material)}",
                    j.material, j.issued_bags, "bags",
                    f"cleaning_job:{j.pk}", j.created_at, j.date,
                    balance_key="cleaning_bags", direction="in",
                    resource="cleaning-jobs", record_id=j.pk)
            _Raw = _model("procurement.RawMaterialReceipt")
            for r in _Raw.objects.all().order_by("-created_at")[:500]:
                add("raw_receipt", f"Raw {mat(r.material_type)}",
                    r.material_type, r.num_bags, "bags",
                    f"raw_receipt:{r.pk}", r.created_at, r.date,
                    balance_key="raw_store_bags", direction="in",
                    resource="raw-receipts", record_id=r.pk)
            _Transfer = _model("bag_stock.ProductionTransfer")
            for h in _Transfer.objects.filter(
                    received_bags__gt=0).order_by("-created_at")[:500]:
                add("production_received", f"Clean {mat(h.material)}",
                    h.material, h.received_bags, "bags",
                    f"production_handover:{h.pk}", h.created_at,
                    h.date, balance_key="production_bags",
                    direction="in", resource="production-handovers",
                    record_id=h.pk)
                add("clean_sent", f"Clean {mat(h.material)}",
                    h.material, h.received_bags, "bags",
                    f"production_handover:{h.pk}", h.created_at,
                    h.date, balance_key="clean_store_bags",
                    direction="out", resource="production-handovers",
                    record_id=h.pk)
        if role == "gm":
            Goods = _model("bag_stock.SalesGoodsHandover")
            for h in Goods.objects.filter(recipient_id=target.pk, status__in=("received", "resolved"))[:500]:
                add("goods_collected", f"Goods {mat(h.material)}",
                    h.material, h.packs, "packs",
                    f"sales_handover:{h.pk}", h.created_at, h.date,
                    balance_key="packs_in_hand", direction="in",
                    resource="sales-handovers", record_id=h.pk)
            held, received, manager_sent = _manager_money_allocation(target)
            received_total = sum(received.values())
            Receipt = _model("commerce.MoneyHandoverReceipt")
            Sale = _model("commerce.ReportedSale")
            for r in Receipt.objects.filter(
                    actor_id=target.pk,
                    handover__route="sales_to_gm").select_related(
                    "handover").order_by("-created_at")[:500]:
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
                    status="confirmed").order_by("-created_at")[:500]:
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
    for r in Receipt.objects.filter(received_by_id=target.pk).order_by("-created_at")[:500]:
        add("raw_receipt", f"Raw {mat(r.material_type)}", r.material_type,
            r.num_bags, "bags", f"raw_receipt:{r.pk}", r.created_at, r.date,
            balance_key="raw_store_bags", direction="in",
            resource="raw-receipts", record_id=r.pk)
    Job = _model("bag_stock.CleaningJob")
    for j in Job.objects.filter(issued_by_id=target.pk).order_by("-created_at")[:500]:
        add("cleaning_sent", f"Cleaning {mat(j.material)}", j.material,
            j.issued_bags, "bags", f"cleaning_job:{j.pk}", j.created_at,
            j.date, balance_key="cleaning_bags", direction="in",
            resource="cleaning-jobs", record_id=j.pk)
        add("cleaning_sent_raw", f"Raw {mat(j.material)}", j.material,
            j.issued_bags, "bags", f"cleaning_job:{j.pk}", j.created_at,
            j.date, balance_key="raw_store_bags", direction="out",
            resource="cleaning-jobs", record_id=j.pk)
    CReturn = _model("bag_stock.CleaningReturn")
    for r in CReturn.objects.filter(received_by_id=target.pk).order_by("-created_at")[:500]:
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
                      "production_accepted"))[:500]:
        add("bag_movement", f"Bags {mat(m.material)}", m.material, m.bags,
            "bags", f"bag_movement:{m.pk}", m.created_at, m.occurred_on,
            balance_key=("clean_bags_in_hand" if m.to_location == "production"
                         else f"{m.to_location}_bags" if m.to_location
                         else f"{m.from_location}_bags"),
            direction="in" if m.to_location else "out",
            resource="bag-movements", record_id=m.pk)
    Event = _model("bag_stock.FinishedStockEvent")
    for e in Event.objects.filter(recorded_by_id=target.pk).exclude(
            kind__in=("packaged", "sent", "received", "returned"))[:500]:
        add("finished_event", f"Packs {mat(e.material)}", e.material, e.packs,
            "packs", f"finished_event:{e.pk}", e.created_at, e.occurred_on,
            balance_key=("finished_store_packs" if e.kind == "received"
                         else "packs_in_hand"),
            direction="out" if e.kind == "sent" else "in",
            resource="finished-events", record_id=e.pk)
    Milling = _model("bag_stock.MillingRecord")
    for r in Milling.objects.filter(officer_id=target.pk).order_by("-created_at")[:500]:
        add("milling", f"Milling {mat(r.material)}", r.material, r.powder_kg,
            "kg", f"milling_record:{r.pk}", r.created_at, r.date,
            balance_key="milled_flour", direction="in",
            resource="milling-records", record_id=r.pk)
        add("milling_bags_used", f"Clean {mat(r.material)}", r.material, r.bags, "bags",
            f"milling_record:{r.pk}", r.created_at, r.date,
            balance_key="clean_bags_in_hand", direction="out",
            resource="milling-records", record_id=r.pk)
    Packaging = _model("bag_stock.PackagingRecord")
    for r in Packaging.objects.filter(officer_id=target.pk).order_by("-created_at")[:500]:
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
    for h in Transfer.objects.filter(sent_by_id=target.pk, status="accepted").order_by("-created_at")[:500]:
        add("production_handover_sent", f"Clean {mat(h.material)}", h.material,
            h.bags, "bags", f"production_handover:{h.pk}", h.created_at,
            h.date, balance_key="clean_store_bags", direction="out",
            resource="production-handovers", record_id=h.pk)
    for h in Transfer.objects.filter(recipient_id=target.pk, status="accepted").order_by("-created_at")[:500]:
        add("production_handover_received", f"Clean {mat(h.material)}",
            h.material, h.bags, "bags", f"production_handover:{h.pk}",
            h.created_at, h.date, balance_key="clean_bags_in_hand",
            direction="in", resource="production-handovers", record_id=h.pk)
    FinishedH = _model("bag_stock.FinishedHandover")
    for h in FinishedH.objects.filter(sent_by_id=target.pk, received_packs__gt=0).order_by("-created_at")[:500]:
        add("finished_handover_sent", f"Packs {mat(h.material)}", h.material,
            h.received_packs, "packs", f"finished_handover:{h.pk}", h.created_at,
            h.date, balance_key="packs_in_hand", direction="out",
            resource="finished-handovers", record_id=h.pk)
    for h in FinishedH.objects.filter(recipient_id=target.pk, received_packs__gt=0).order_by("-created_at")[:500]:
        add("finished_handover_received", f"Packs {mat(h.material)}",
            h.material, h.received_packs, "packs", f"finished_handover:{h.pk}",
            h.created_at, h.date, balance_key="finished_store_packs",
            direction="in", resource="finished-handovers", record_id=h.pk)
    Goods = _model("bag_stock.SalesGoodsHandover")
    for h in Goods.objects.filter(sent_by_id=target.pk, status__in=("received", "resolved"))[:500]:
        add("goods_sent", f"Packs {mat(h.material)}", h.material, h.packs,
            "packs", f"sales_handover:{h.pk}", h.created_at, h.date,
            balance_key="finished_store_packs", direction="out",
            resource="sales-handovers", record_id=h.pk)
    for h in Goods.objects.filter(recipient_id=target.pk, status__in=("received", "resolved"))[:500]:
        add("goods_collected", f"Goods {mat(h.material)}", h.material,
            h.packs, "packs", f"sales_handover:{h.pk}", h.created_at, h.date,
            balance_key="packs_in_hand", direction="in",
            resource="sales-handovers", record_id=h.pk)
    # Owner 2026-12-27: no bran in production custody/history.
    _bran_history = [] if A.role_of(target) == "production" else None
    BranReceipt = _model("production.BranReceipt")
    for r in ([] if _bran_history is not None else
              BranReceipt.objects.filter(received_by_id=target.pk).order_by("-created_at")[:500]):
        add("bran_receipt", f"Bran {mat(r.material_type)}", r.material_type,
            r.qty_sacks, "bags", f"bran_receipt:{r.pk}", r.created_at, r.date,
            balance_key="bran_bags", direction="in",
            resource="bran-receipts", record_id=r.pk)
    BrandSale = _model("production.BrandSale")
    for r in ([] if _bran_history is not None else
              BrandSale.objects.filter(recorded_by_id=target.pk).order_by("-created_at")[:500]):
        add("bran_sale", f"Bran {mat(r.material_type)}", r.material_type,
            r.qty_sacks, "bags", f"bran_sale:{r.pk}", r.created_at, r.date,
            balance_key="bran_bags", direction="out",
            resource="bran-sales", record_id=r.pk)
    for c in ([] if _bran_history is not None else
              BranCollection.objects.filter(recorded_by_id=target.pk, status="confirmed").order_by("-created_at")[:500]):
        add("bran_collection", f"Bran {mat(c.material)}", c.material, c.bags,
            "bags", f"bran_collection:{c.pk}", c.created_at, None,
            balance_key="bran_bags", direction="out",
            resource="bran-collections", record_id=c.pk)
    Direct = _model("sales.DirectSalePayment")
    for s_ in Direct.objects.filter(
            recorded_by_id=target.pk,
            status__in=DIRECT_SALE_STATUSES).order_by("-created_at")[:500]:
        add("direct_sale", f"Direct {mat(s_.material_type)}", s_.material_type,
            s_.qty_sold, "packs", f"direct_sale:{s_.pk}", s_.created_at,
            s_.date, balance_key="packs_in_hand", direction="out",
            resource="direct-sales", record_id=s_.pk)
        add("direct_sale_expected", "Direct Money", s_.material_type,
            s_.expected_company_amount, "naira", f"direct_sale:{s_.pk}",
            s_.created_at, s_.date, balance_key="money_in_hand",
            direction="in", resource="direct-sales", record_id=s_.pk,
                payment_method=("cash" if s_.amount_received_cash and not s_.amount_received_transfer else "transfer" if s_.amount_received_transfer and not s_.amount_received_cash else "mixed" if s_.amount_received_cash and s_.amount_received_transfer else None))
    Reported = _model("commerce.ReportedSale")
    for r in Reported.objects.filter(recorded_by_id=target.pk).order_by("-created_at")[:500]:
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
                r.created_at, r.date,
                balance_key=f"commission_{r.material}",
                direction="in", resource="reported-sales", record_id=r.pk)
    # SM packs movement completeness (2026-12-29c 9): own sales and
    # distributions to team members take packs out of the SM's hand;
    # team returns (below) bring them back.
    if role == "sales_manager":
        for r in Reported.objects.filter(
                recorded_by_id=target.pk).order_by("-created_at")[:500]:
            _sold_packs = getattr(r, "packs", None) or 0
            if _sold_packs:
                add("sale_packs_out", f"Packs {mat(r.material)}",
                    r.material, _sold_packs, "packs",
                    f"reported_sale:{r.pk}", r.created_at, r.date,
                    balance_key="packs_in_hand", direction="out",
                    resource="reported-sales", record_id=r.pk)
        Distribution = _model("sales.SalesDistributionRecord")
        for d in Distribution.objects.filter(
                recorded_by_id=target.pk).order_by("-created_at")[:500]:
            add("distribution_out", f"Packs {mat(d.material_type)}",
                d.material_type, d.qty_given, "packs",
                f"distribution:{d.pk}", d.created_at, d.date,
                balance_key="packs_in_hand", direction="out",
                resource="distributions", record_id=d.pk)
    # Team sales: company due accumulates to the SM (2026-12-27).
    TeamResult = _model("sales.SalesResult")
    for r in TeamResult.objects.filter(
            recorded_by_id=target.pk, is_corrected=False).order_by("-created_at")[:500]:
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
                r.created_at, r.date,
                balance_key=f"commission_{r.material_type}",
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
                status__in=("received", "resolved"))[:500]:
            value = h.packs * _expected_pack_value(
                "sales_manager", h.material, h.pack_size_kg)
            add("expected_goods", f"Expected {mat(h.material)}",
                h.material, value, "naira", f"sales_handover:{h.pk}",
                h.created_at, h.date,
                balance_key=f"expected_goods_{h.material}",
                direction="in", resource="sales-handovers",
                record_id=h.pk)
    Handover = _model("commerce.MoneyHandover")
    for h in Handover.objects.filter(sender_id=target.pk, status="confirmed").order_by("-created_at")[:500]:
        add("money_sent", "Money Sent", None, h.amount, "naira",
            f"money_handover:{h.pk}", h.created_at, h.date,
            balance_key="money_in_hand", direction="out",
            resource="money-handovers", record_id=h.pk,
            payment_method=h.method)
    for h in Handover.objects.filter(recipient_id=target.pk, status="confirmed").order_by("-created_at")[:500]:
        add("money_received", "Money Received", None, h.amount, "naira",
            f"money_handover:{h.pk}", h.created_at, h.date,
            balance_key="money_in_hand", direction="in",
            resource="money-handovers", record_id=h.pk,
            payment_method=h.method)
    items.sort(key=lambda x: x["_sort"] or timezone.now(), reverse=True)
    for item in items:
        item.pop("_sort", None)
    return items[:limit]


def custody_payload(target, role_override=None, month=None):
    from .request_cache import memo as _memo
    return _memo(("custody_payload", getattr(target, "pk", None),
                  role_override, month),
                 lambda: _custody_payload_impl(target, role_override,
                                               month))


def _month_balances(target, role, month):
    """That month's balance rows for this role (month_scope
    semantics: recorded activity in the month, zero when none)."""
    from .month_scope import month_location_rows, month_money
    rows = month_location_rows(month)
    by_key = {}
    for r in rows:
        by_key.setdefault(r["key"], {})[r["material"]] = r
    money = month_money(month, role, target)
    out = []

    def loc(key, rename=None, label=None):
        for mat in MATERIALS:
            row = dict((by_key.get(key) or {}).get(mat) or {})
            if not row:
                continue
            if rename:
                row["key"] = rename
                row["unique_key"] = f"{rename}_{mat}"
            if label:
                row["label"] = f"{label} {mat.title()}"
            out.append(row)

    if role in ("md", "gm"):
        for mat in MATERIALS:
            bm = money["by_material"][mat]
            for _key, _label, _val in (
                    ("direct_sales", "Direct", bm["direct"]),
                    ("manager_sales", "Manager", bm["manager"]),
                    ("total_sales", "Total", bm["total"])):
                _row = _balance(f"{_key}_{mat}",
                                f"{_label} {mat.title()}", mat,
                                "naira", _val)
                _row.update({
                    "gross_sold": num(_val),
                    "basis": "month_activity_expected",
                    "caption": ("Expected company money recorded "
                                "in the selected month"),
                })
                out.append(_row)
        for key in ("raw_store_bags", "clean_store_bags",
                    "cleaning_bags", "production_bags", "milled_flour",
                    "production_packs", "finished_store_packs",
                    "sales_packs", "gm_packs", "team_packs",
                    "warehouse_packs", "bran_bags"):
            loc(key)
            for row in out:
                if row["key"] == key:
                    row["scope"] = "location"
        for mat in MATERIALS:
            sales = (by_key.get("sales_packs") or {}).get(mat) or {}
            team = (by_key.get("team_packs") or {}).get(mat) or {}
            row = _balance(
                "packs_in_hand", f"Packs {mat.title()}", mat, "packs",
                dec(sales.get("total"), Decimal("0"))
                + dec(team.get("total"), Decimal("0")),
                pending=dec(team.get("pending"), Decimal("0")),
                pack_size_kg=10)
            row["scope"] = "location"
            row["month"] = month
            row["basis"] = "month_activity"
            out.append(row)
        out.append(_balance("money_in_hand", "Money Held", None,
                            "naira", money["expected_total"]))
    elif role == "raw_store":
        for key in ("raw_store_bags", "clean_store_bags",
                    "cleaning_bags", "bran_bags"):
            loc(key)
    elif role == "production":
        loc("production_bags", rename="clean_bags_in_hand",
            label="Clean")
        loc("milled_flour")
        loc("production_packs", rename="packs_in_hand", label="Packs")
    elif role == "finished_store":
        loc("finished_store_packs")
    elif role == "sales_manager":
        loc("sales_packs", rename="packs_in_hand", label="Packs")
        for mat in MATERIALS:
            bm = money["by_material"][mat]
            out.append(_balance(f"sold_money_{mat}",
                                f"Sold {mat.title()}", mat, "naira",
                                bm["manager"]))
            out.append(_balance(f"commission_{mat}",
                                f"Commission {mat.title()}", mat,
                                "naira",
                                money["commission_by_material"][mat]))
        out.append(_balance(
            "money_in_hand", "Company Money", None, "naira",
            sum((money["by_material"][m]["manager"]
                 for m in MATERIALS), Decimal("0"))))
        out.append(_balance(
            "commission_retained", "Commission", None, "naira",
            sum(money["commission_by_material"].values(),
                Decimal("0"))))
    for row in out:
        row.setdefault("month", month)
        row.setdefault("basis", "month_activity")
    return out


def _custody_payload_impl(target, role_override=None, month=None):
    from .month_scope import is_past_month
    role = role_override or A.role_of(target)
    _month = month if is_past_month(month) else None
    balances = []
    Position = _model("bag_stock.BagPosition")
    positions = {(p.material, p.location): p.bags for p in Position.objects.all()}

    if role == "md":
        # MD dashboard: money cards only (owner 2026-12-25).
        balances = md_balances(target)
    elif role == "gm":
        # GM dashboard: direct money, manager money, goods only.
        balances = gm_balances(target)
    if role == "raw_store":
        # Short two-word labels; no transit/awaiting card (owner).
        labels = {"raw_store": "Raw", "clean_store": "Clean",
                  "cleaning": "Cleaning"}
        from .balances import pending_clean_bags as _pcb
        for location, label in labels.items():
            for mat in MATERIALS:
                _qty = positions.get((mat, location), 0)
                _pending = (_pcb(mat) if location == "clean_store"
                            else _qty if location == "cleaning" else 0)
                balances.append(_balance(
                    f"{location}_bags", f"{label} {mat.title()}", mat, "bags",
                    _qty, pending=_pending))
    if role == "raw_store":
        from .balances import bran_balances as _bran_rows
        _rows = _bran_rows()
        for mat in MATERIALS:
            balances.append(_rows[mat])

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
            _row = _balance("milled_flour", f"Flour {mat.title()}", mat,
                            "kg", kg if kg is not None else 0)
            if mat in powder and kg is None:
                # Unknown is not zero (Sarah item 1).
                _row.update({"quantity": None, "total": None,
                             "available": None, "unknown": True})
            balances.append(_row)
    if role == "production":
        rows = list(FinishedProd.objects.filter(officer_id=target.pk))
        seen = {(r.material, str(r.pack_size_kg)) for r in rows}
        for mat in MATERIALS:
            if (mat, "10.00") not in seen and (mat, "10") not in seen:
                balances.append(_balance(
                    "packs_in_hand", f"Packs {mat.title()}", mat,
                    "packs", 0, pack_size_kg=10))
        from .balances import pending_production_packs as _ppp
        for r in rows:
            balances.append(_balance(
                "packs_in_hand", f"Packs {r.material.title()}",
                r.material, "packs", r.packs, pack_size_kg=r.pack_size_kg,
                pending=_ppp(target.pk, r.material, r.pack_size_kg)))

    if role == "finished_store":
        Store = _model("bag_stock.FinishedStoreStock")
        rows = list(Store.objects.all())
        seen = {(r.material, str(r.pack_size_kg)) for r in rows}
        for mat in MATERIALS:
            if (mat, "10.00") not in seen and (mat, "10") not in seen:
                balances.append(_balance(
                    "finished_store_packs", f"Packs {mat.title()}", mat,
                    "packs", 0, pack_size_kg=10))
        from .balances import pending_finished_packs as _pfp
        for r in rows:
            balances.append(_balance(
                "finished_store_packs", f"Packs {r.material.title()}",
                r.material, "packs", r.packs, pack_size_kg=r.pack_size_kg,
                pending=_pfp(r.material, r.pack_size_kg)))

    if role == "sales_manager":
        balances.extend(sm_balances(target))

    if _month:
        balances = _month_balances(target, role, _month)

    def total(unit, key=None, material=None):
        return num(sum(dec(b["quantity"] or 0, Decimal("0")) for b in balances
                       if b.get("scope") != "location"
                       and b["unit"] == unit
                       and not b["key"].startswith("team_packs_")
                       and not (role == "gm" and b["key"] == "packs_in_hand")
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
            else sum(dec(b["quantity"] or 0, Decimal("0")) for b in balances
                     if b.get("scope") != "location"
                     and b["unit"] == "naira"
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
            dec(b.get("gross_sold", b["quantity"]) or 0, Decimal("0"))
            for b in balances
            if b["key"].startswith("sold_money_"))),
        "expected_goods_by_material": {
            m: money_str(next(
                (b["quantity"] for b in balances
                 if b["key"] == f"expected_goods_{m}"), 0))
            for m in MATERIALS},
        "total_expected_goods_money": money_str(sum(
            dec(b["quantity"] or 0, Decimal("0")) for b in balances
            if b["key"].startswith("expected_goods_"))),
        "expected_goods_money": money_str(sum(
            dec(b["quantity"] or 0, Decimal("0")) for b in balances
            if b["key"].startswith("expected_goods_"))),
    }
    # Balance totals (Sarah 2026-12-30d): bags total is maize +
    # wheat, and Available + Pending = Total, from the same balance
    # rows the screens show. Bran bags stay separate.
    def _split(unit, exclude_bran=True):
        rows = [b for b in balances if b.get("scope") != "location"
                and b["unit"] == unit
                and not b["key"].startswith("team_packs_")
                and not (role == "gm" and b["key"] == "packs_in_hand")
                and not (exclude_bran and b["key"] == "bran_bags")]
        avail = sum((dec(b.get("available") or 0) for b in rows), Decimal("0"))
        pend = sum((dec(b.get("pending") or 0) for b in rows), Decimal("0"))
        by_mat = {}
        for m in MATERIALS:
            ma = sum((dec(b.get("available") or 0) for b in rows
                      if b["material"] == m), Decimal("0"))
            mp = sum((dec(b.get("pending") or 0) for b in rows
                      if b["material"] == m), Decimal("0"))
            by_mat[m] = {"available": num(ma), "pending": num(mp),
                         "total": num(ma + mp)}
        return {"available": num(avail), "pending": num(pend),
                "total": num(avail + pend), "by_material": by_mat}
    _bags_split = _split("bags")
    _packs_split = _split("packs", exclude_bran=False)
    totals.update({
        "bags": _bags_split,
        "bags_available": _bags_split["available"],
        "bags_pending": _bags_split["pending"],
        "bags_total": _bags_split["total"],
        "bags_available_by_material": {
            m: _bags_split["by_material"][m]["available"] for m in MATERIALS},
        "bags_pending_by_material": {
            m: _bags_split["by_material"][m]["pending"] for m in MATERIALS},
        "packs": _packs_split,
        "packs_available": _packs_split["available"],
        "packs_pending_total": _packs_split["pending"],
        "packs_total_all": _packs_split["total"],
    })
    # Additive aliases the app screens read (same figures, one truth).
    from .balances import (bran_balances as _bb, gm_money_pools,
                           money_pending as _mp, stock_by_location)
    _bran_rows = _bb()
    totals.update({
        "flour_kg": totals["total_powder_kg"],
        "flour_kg_by_material": totals["powder_kg_by_material"],
        "packs_in_hand": totals["total_packs"],
        "bran_in_store": num(sum(r["total"] for r in _bran_rows.values())),
        "bran_by_material": {m: _bran_rows[m] for m in MATERIALS},
        "bran_available_by_material": {
            m: _bran_rows[m]["available"] for m in MATERIALS},
        "bran_pending_by_material": {
            m: _bran_rows[m]["pending"] for m in MATERIALS},
    })
    _money_total = money_in_hand(target, role) if role in (
        "sales_manager", "gm", "md") else Decimal("0")
    _money_pending = _mp(target.pk) if role in (
        "sales_manager", "gm") else Decimal("0")
    totals.update({
        "money_total": money_str(_money_total),
        "money_pending": money_str(_money_pending),
        "money_available": money_str(_money_total - _money_pending),
        "cash_to_send": money_str(_money_total - _money_pending),
    })
    if role == "sales_manager":
        _sold_held, _sold_gross = sm_sold_money(target)
        # True gross sold (before retained commission), own + team.
        _Sale = _model("commerce.ReportedSale")
        _Result = _model("sales.SalesResult")
        _true_gross = {}
        for _m in MATERIALS:
            _own = _Sale.objects.filter(
                recorded_by_id=target.pk, material=_m).aggregate(
                n=Sum("total"))["n"] or Decimal("0")
            _team = Decimal("0")
            for _r in _Result.objects.filter(
                    recorded_by_id=target.pk, material_type=_m,
                    is_corrected=False):
                _team += dec(_r.qty_sold) * dec(_r.unit_price)
            _true_gross[_m] = dec(_own) + _team
        totals.update({
            "gross_sold_money": money_str(sum(_true_gross.values())),
            "gross_sold_by_material": {
                m: money_str(_true_gross[m]) for m in MATERIALS},
            "expected_sold_money": money_str(sum(_sold_gross.values())),
            "sold_still_held": money_str(sum(_sold_held.values())),
            "commission_retained": totals["commission_retained_naira"],
            # SM debt (Sarah 2026-12-31) = sold money not sent to
            # the GM (money_in_hand: expected company money less
            # what the GM confirmed receiving, opening included)
            # + expected company value of unsold packs with him
            # and his team. Cash to send stays the sold-money
            # Available part only.
            "sold_money_not_sent_to_gm": money_str(_money_total),
            "unsold_packs_value": money_str(sum(
                dec(totals["expected_goods_by_material"][m])
                for m in MATERIALS)),
            "owes_company": money_str(_money_total + sum(
                dec(totals["expected_goods_by_material"][m])
                for m in MATERIALS)),
            "expected_goods_owed": money_str(sum(
                dec(totals["expected_goods_by_material"][m])
                for m in MATERIALS)),
        })
    if role == "gm":
        _pools = gm_money_pools(target)
        totals.update({
            "direct_sales_money": money_str(
                dec(_pools["direct_sales"]["available"])),
            "direct_sales_total": money_str(
                dec(_pools["direct_sales"]["total"])),
            "direct_sales_pending": money_str(
                dec(_pools["direct_sales"]["pending"])),
            "sales_managers_money": money_str(
                dec(_pools["sales_manager_money"]["available"])),
            "sales_manager_money": money_str(
                dec(_pools["sales_manager_money"]["available"])),
            "sales_managers_money_total": money_str(
                dec(_pools["sales_manager_money"]["total"])),
            "sales_managers_money_pending": money_str(
                dec(_pools["sales_manager_money"]["pending"])),
            "bran_money": money_str(dec(_pools["bran_money"]["available"])),
            "bran_money_available": money_str(
                dec(_pools["bran_money"]["available"])),
            "bran_money_pending": money_str(
                dec(_pools["bran_money"]["pending"])),
            "bran_money_total": money_str(
                dec(_pools["bran_money"]["total"])),
            "bran_balance": money_str(
                dec(_pools["bran_money"]["available"])),
            # GM debt / money in hand (Sarah 2027-01-01) = direct
            # + Sales Manager + bran money Available in his hand,
            # each exactly that Send-to-MD source's Available.
            # Unsold GM packs are never GM debt; sent-unconfirmed
            # money is Pending, separate.
            "direct_not_yet_sent_to_md": money_str(
                dec(_pools["direct_sales"]["available"])),
            "direct_sales_not_yet_sent": money_str(
                dec(_pools["direct_sales"]["available"])),
            "manager_not_yet_sent_to_md": money_str(
                dec(_pools["sales_manager_money"]["available"])),
            "sales_manager_money_not_yet_sent": money_str(
                dec(_pools["sales_manager_money"]["available"])),
            "bran_not_yet_sent_to_md": money_str(
                dec(_pools["bran_money"]["available"])),
            "bran_money_not_yet_sent": money_str(
                dec(_pools["bran_money"]["available"])),
            "gm_not_yet_sent_to_md": money_str(
                dec(_pools["direct_sales"]["available"])
                + dec(_pools["sales_manager_money"]["available"])
                + dec(_pools["bran_money"]["available"])),
            "owes_company": money_str(
                dec(_pools["direct_sales"]["available"])
                + dec(_pools["sales_manager_money"]["available"])
                + dec(_pools["bran_money"]["available"])),
            "gm_to_md_pending": money_str(
                dec(_pools["direct_sales"]["pending"])
                + dec(_pools["sales_manager_money"]["pending"])
                + dec(_pools["bran_money"]["pending"])),
            # Money in your hand = direct + manager + bran
            # Available; Pending separate; total = both.
            "money_in_your_hand": money_str(
                dec(_pools["direct_sales"]["available"])
                + dec(_pools["sales_manager_money"]["available"])
                + dec(_pools["bran_money"]["available"])),
            "money_in_hand": money_str(
                dec(_pools["direct_sales"]["available"])
                + dec(_pools["sales_manager_money"]["available"])
                + dec(_pools["bran_money"]["available"])),
            "money_in_your_hand_pending": money_str(
                dec(_pools["direct_sales"]["pending"])
                + dec(_pools["sales_manager_money"]["pending"])
                + dec(_pools["bran_money"]["pending"])),
            "money_in_your_hand_total": money_str(
                dec(_pools["direct_sales"]["total"])
                + dec(_pools["sales_manager_money"]["total"])
                + dec(_pools["bran_money"]["total"])),
            "money_available": money_str(
                dec(_pools["direct_sales"]["available"])
                + dec(_pools["sales_manager_money"]["available"])
                + dec(_pools["bran_money"]["available"])),
            "cash_to_send": money_str(
                dec(_pools["direct_sales"]["available"])
                + dec(_pools["sales_manager_money"]["available"])
                + dec(_pools["bran_money"]["available"])),
            "money_pending": money_str(
                dec(_pools["direct_sales"]["pending"])
                + dec(_pools["sales_manager_money"]["pending"])
                + dec(_pools["bran_money"]["pending"])),
            "money_total": money_str(
                dec(_pools["direct_sales"]["total"])
                + dec(_pools["sales_manager_money"]["total"])
                + dec(_pools["bran_money"]["total"])),
            "money_sources": _pools,
            "send_to_md_sources": [
                {"key": "direct_sales", "source": "direct_sales",
                 "label": "Direct sales",
                 **_pools["direct_sales"]},
                {"key": "sales_manager_money",
                 "source": "sales_manager_money",
                 "label": "Sales manager money",
                 **_pools["sales_manager_money"]},
                {"key": "bran_money", "source": "bran_money",
                 "value": "bran_money", "alias": "bran",
                 "label": "Bran", **_pools["bran_money"]}],
        })
    if role == "md":
        Receipt = _model("commerce.MoneyHandoverReceipt")
        _received_md = Receipt.objects.filter(actor_id=target.pk).exclude(
            corrections__status="approved").aggregate(
            n=Sum("amount"))["n"] or Decimal("0")
        from .balances import money_incoming as _mi
        totals.update({
            "cash_received_by_md": money_str(_received_md),
            "awaiting_md": money_str(_mi(target.pk)),
            "direct_sales_money": money_str(sum(
                (dec(b["quantity"], Decimal("0")) for b in balances
                 if b["key"].startswith("direct_sales_")),
                Decimal("0"))),
            "sales_managers_money": money_str(sum(
                (dec(b["quantity"], Decimal("0")) for b in balances
                 if b["key"].startswith("manager_sales_")),
                Decimal("0"))),
            "direct_gross_sold": money_str(sum(
                (dec(b.get("gross_sold"), Decimal("0"))
                 for b in balances
                 if b["key"].startswith("direct_sales_")),
                Decimal("0"))),
            "manager_gross_sold": money_str(sum(
                (dec(b.get("gross_sold"), Decimal("0"))
                 for b in balances
                 if b["key"].startswith("manager_sales_")),
                Decimal("0"))),
            "money_rows_basis": ("month_activity_expected" if _month else "net_held"),
            "bran_money": money_str(_agg(
                _model("production.BrandSale").objects.all(),
                "amount_cash") + _agg(
                _model("production.BrandSale").objects.all(),
                "amount_transfer")),
        })
    if _month:
        from .month_scope import month_location_rows as _mlr
        _stock_locations = _mlr(_month)
    else:
        _stock_locations = stock_by_location()
        if role in ("md", "gm"):
            # Dashboard cards count factory locations; custody
            # balances must carry those same rows or the card detail
            # falls back to history sums (2026-12-30f). Tagged
            # scope=location, excluded from personal totals above.
            _have = {(b["key"], b["material"]) for b in balances}
            for _row in _stock_locations:
                if (_row["key"], _row["material"]) in _have:
                    continue
                _loc_row = dict(_row)
                _loc_row["scope"] = "location"
                balances.append(_loc_row)
    if role == "production":
        _stock_locations = [r for r in _stock_locations
                            if r["key"] != "bran_bags"]
        for _k in ("bran_bags_by_material", "total_bran_bags",
                   "bran_in_store", "bran_by_material",
                   "bran_available_by_material",
                   "bran_pending_by_material"):
            totals.pop(_k, None)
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
    _comm = commission_by_material(target, role)
    totals.update({
        "commission_by_material": {
            m: money_str(_comm[m]) for m in MATERIALS},
        "commission_maize": money_str(_comm.get("maize", 0)),
        "commission_wheat": money_str(_comm.get("wheat", 0)),
        "commission_total": money_str(sum(_comm.values())),
        "packs_total": totals.get("total_packs"),
        "packs_maize": (totals.get("packs_by_material") or {}).get("maize"),
        "packs_wheat": (totals.get("packs_by_material") or {}).get("wheat"),
    })
    try:
        from .notifications import needs_action_count as _nac
        _needs = _nac(target.pk)
    except Exception:
        _needs = 0
    _stock_balances = []
    if _month:
        _stock_balances = [dict(r) for r in _stock_locations]
    elif role == "md":
        try:
            from .balances import location_totals as _lt
            _loc2 = _lt()
            for _key in ("raw_store_bags", "clean_store_bags",
                         "cleaning_bags", "production_bags",
                         "finished_store_packs", "sales_packs",
                         "gm_packs", "team_packs",
                         "warehouse_packs", "bran_bags"):
                for _mat in MATERIALS:
                    _row = (_loc2.get(_key) or {}).get(_mat)
                    if _row:
                        _stock_balances.append(dict(_row))
            from .balances import sales_manager_rows as _smr
            _stock_balances.extend(_smr(_loc2))
        except Exception:
            _stock_balances = []
    _history = custody_history(target, role_override=role)
    _snap = None
    if _month:
        from .month_scope import month_money as _mm, \
            snapshot_balances as _snap_fn
        _snap = _snap_fn
        _money = _mm(_month, role, target)
        _bran_month = {m: next(
            (r["total"] for r in _stock_locations
             if r["key"] == "bran_bags" and r["material"] == m), 0)
            for m in MATERIALS}
        totals.update({
            "money_total": money_str(_money["expected_total"]),
            "money_pending": "0.00",
            "money_available": money_str(_money["expected_total"]),
            "cash_to_send": money_str(_money["expected_total"]),
            "money_naira": money_str(_money["expected_total"]),
            "expected_company_money_in_hand": money_str(
                _money["expected_total"]),
            "commission_retained_naira": money_str(sum(
                _money["commission_by_material"].values(),
                Decimal("0"))),
            "commission_by_material": {
                m: money_str(_money["commission_by_material"][m])
                for m in MATERIALS},
            "commission_total": money_str(sum(
                _money["commission_by_material"].values(),
                Decimal("0"))),
            "bran_in_store": num(sum(
                dec(v, Decimal("0")) for v in _bran_month.values())),
            "total_bran_bags": num(sum(
                dec(v, Decimal("0")) for v in _bran_month.values())),
            "bran_bags_by_material": _bran_month,
        })
        _history = [h for h in _history
                    if str(h.get("date") or "")[:7] == _month]
    return {"user": user_out(target), "role": role, "roles": _roles,
            "month": _month,
            "month_basis": ("month_activity" if _month else "current"),
            "month_opening": (_snap(_month, "opening")
                              if _month and _snap else None),
            "stock_balances": _stock_balances,
            "home_screen_id": HOME_SCREEN.get(role),
            "balances": balances, "totals": totals,
            "stock_by_location": _stock_locations,
            "notifications_unread": _unread, "unread_count": _unread,
            "needs_action_count": _needs,
            "history": _history}


def _audit(actor, target, action):
    try:
        AuditLog = _model("audit.AuditLog")
        AuditLog.objects.create(
            user_id=actor.pk, user_name=getattr(actor, "full_name", "") or "",
            user_role=A.role_of(actor) or "", module="api_v1", action=action,
            object_type="accounts.User", object_id=str(target.pk),
            description=(f"MD {'acted as' if action == 'act_as' else 'viewed'} "
                         f"{target.full_name} ({A.role_of(target)})"
                         f"{' and performed a duty in that role' if action == 'act_as' else ' (act-as entry)'}."))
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
        payload = custody_payload(
            member, month=request.GET.get("month"))
        by_material = {m: [b for b in payload["balances"]
                           if b["material"] == m] for m in MATERIALS}
        from .aggregates import custodian_figures
        _fig = custodian_figures(
            member.pk, month=request.GET.get("month"))
        staff.append({
            "id": member.pk, "user_id": member.pk,
            "name": _fig.get("name"), "full_name": _fig.get("full_name"),
            "staff_name": _fig.get("staff_name"),
            "initials": _fig.get("initials"),
            "user": payload["user"], "role": member_role,
            "role_title": _fig.get("role_title"),
            "role_label": _fig.get("role_label"),
            "holdings": _fig.get("holdings"),
            "packs": _fig.get("packs"), "bags": _fig.get("bags"),
            "flour_kg": _fig.get("flour_kg"),
            "money": _fig.get("money"),
            "home_screen_id": payload["home_screen_id"],
            "balances": payload["balances"],
            "balances_by_material": by_material,
            "totals": payload["totals"],
            "history": payload.get("history"),
        })
    from .aggregates import who_holds_payload
    _who = who_holds_payload(month=request.GET.get("month"))
    return ok(staff, count=len(staff), custodians=staff,
              who_holds_what=_who["pending"],
              pending_handovers=_who["pending"],
              pending=_who["pending"],
              pending_count=_who["pending_count"],
              history=_who["history"],
              recent_history=_who["history"],
              history_count=_who["history_count"])


def custody_view(request, ep, user, role, data, pid):
    path = ep["path"]
    if path == "/api/v1/custody/me/":
        _want = (request.GET.get("role") or "").strip()
        _month = request.GET.get("month")
        if _month:
            from .month_scope import is_valid as _mv
            if not _mv(_month):
                return err(422, "validation_failed",
                           "Choose a valid month (YYYY-MM).",
                           {"month": ["Use YYYY-MM."]})
        if _want:
            from .role_management import effective_roles as _eff
            if _want not in _eff(user):
                return err(403, "forbidden_role",
                           "You do not hold or cover that role.")
            _payload = custody_payload(user, role_override=_want,
                                       month=_month)
        else:
            _payload = custody_payload(user, month=_month)
        if _month:
            from .changes_20261230 import month_options as _mo
            _payload["month_options"] = _mo()
            _payload["balances_note"] = (
                "Balances and history show the selected month's "
                "recorded activity; a month with no records is "
                "zero. Current month shows live balances carried "
                "forward.")
        return ok(_payload)
    # MD-only below: explicit check because dispatch allows GM oversight GETs.
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the MD can view another staff member's account.")
    target = A.user_model().objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if target is None:
        return err(404, "not_found", "Staff member not found.")
    _month = request.GET.get("month")
    if _month:
        from .month_scope import is_valid as _mv
        if not _mv(_month):
            return err(422, "validation_failed",
                       "Choose a valid month (YYYY-MM).",
                       {"month": ["Use YYYY-MM."]})
    payload = custody_payload(target, month=_month)
    _audit(user, target, "view_as" if "view-as" in path else "custody_view")
    if "view-as" in path:
        try:
            from .aggregates import incoming_handovers
            _needs = incoming_handovers(target).get("needs_action", [])
        except Exception:
            _needs = []
        payload.update({
            "view_as": True, "act_as": True, "read_only": False,
            "needs_action": _needs,
            "notifications": _needs,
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
    # Sanity cap (Sarah item 1): flour cannot exceed 100 kg per bag
    # milled (expected 83). 800,000 kg for a few bags is a typo, and
    # must never enter stock. Above-expected within the cap stays
    # "ok" under the existing warning tiers below.
    if not fields and powder > bags * Decimal("100"):
        fields["powder_kg"] = [
            f"Flour cannot be more than {bags * 100} kg for {bags} "
            f"bags (expected {bags * 83} kg). Check the figure."]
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
        _labour_rate = _cleaner_rate = None
        try:
            from .contract_b import labour_rates_at
            _labour_rate, _cleaner_rate = labour_rates_at(on)
        except Exception:
            pass
        record = Milling.objects.create(
            labour_per_bag_snapshot=_labour_rate,
            cleaner_per_bag_snapshot=_cleaner_rate,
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
        holding.bags = holding.bags - bags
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
    from .handover_ops import whole_qty as _wq
    from . import enforcement as _E
    try:
        packs = _wq(data.get("packs"), "packs")
        if packs <= 0:
            raise ValueError
    except (_E.ApiError, TypeError, ValueError):
        fields["packs"] = ["Enter the number of packs made."]
        packs = 0
    if size is None or size != Decimal("10"):
        fields["pack_size_kg"] = ["Pack size is locked at 10 kg."]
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
        stock.kg = (stock.kg or Decimal("0")) - used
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
    """Debit exactly, or raise insufficient_balance. No clamp-credit:
    a short sender balance refuses the accept instead of creating
    stock from nothing (Sarah item 1)."""
    from .handover_ops import debit
    debit(model_label, "packs", packs, "packs", **flt)
    return 0


def _credit_stock(model_label, packs, **flt):
    from .handover_ops import credit
    return credit(model_label, "packs", packs, **flt)


def accept_production_handover(transfer, bags=None):
    """Receiver accepted clean bags (all, or the part-accepted qty)."""
    from .handover_ops import move_accepted
    move_accepted("production-handovers", transfer,
                  transfer.bags if bags is None else bags)
    return 0


def accept_finished_handover(handover, packs):
    from .handover_ops import move_accepted
    move_accepted("finished-handovers", handover, packs)
    return 0


def accept_sales_handover(handover, packs=None):
    from .handover_ops import move_accepted
    move_accepted("sales-handovers", handover,
                  handover.packs if packs is None else packs)
    return 0


def accept_warehouse_delivery(delivery, qty=None):
    from .handover_ops import move_accepted
    move_accepted("warehouse-deliveries", delivery,
                  delivery.quantity if qty is None else qty)
    return 0


def debit_direct_sale_goods(sale):
    """GM direct sale: goods leave the GM's in-hand balance, exactly.
    The create cap already checked Available; a shortfall here is a
    real error and propagates (the sale create rolls back)."""
    size = Decimal(str(getattr(sale, "product_size", "10kg")).replace("kg", "") or "10")
    _debit_stock("bag_stock.SalesManagerStock", int(sale.qty_sold),
                 officer_id=sale.recorded_by_id,
                 material=sale.material_type, pack_size_kg=size)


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
         "buyer", "customer_phone", "notes", "amount_paid",
         "payment_status", "payment_method")),
    "money-handovers": ("commerce.MoneyHandover",
        ("date", "reference", "note", "method", "amount", "source")),
    "bran-collections": (None,
        ("material", "customer_name", "customer_phone", "bags", "note",
         "amount_paid", "payment_status", "payment_method")),
    "raw-receipts": ("procurement.RawMaterialReceipt",
        ("date", "material_type", "supplier", "num_bags",
         "approx_weight_kg", "reference_no", "notes")),
    "direct-sales": ("sales.DirectSalePayment",
        ("date", "material_type", "qty_sold", "buyer_name",
         "customer_phone", "customer_location", "notes",
         "amount_received_cash", "amount_received_transfer",
         "payment_type")),
    "distributions": ("sales.SalesDistributionRecord",
        ("date", "material_type", "qty_given", "notes")),
    "warehouse-deliveries": ("finished_store.WarehouseDelivery",
        ("date", "material_type", "quantity", "driver_name",
         "driver_phone", "state", "warehouse_name", "delivery_name",
         "supply_to", "supply_to_phone", "notes")),
    "bran-receipts": ("production.BranReceipt",
        ("date", "material_type", "qty_sacks", "notes")),
    "money-handovers-amount": ("commerce.MoneyHandover",
        ("date", "reference", "note", "method", "amount", "source")),
    "team-results": ("sales.SalesResult",
        ("date", "qty_sold", "qty_returned", "amount_returned", "notes")),
    "sales-results": ("sales.SalesResult",
        ("date", "qty_sold", "qty_returned", "amount_returned", "notes")),
    "warehouse-payments": ("api_v1.WarehousePayment",
        ("date", "amount", "returned_packs", "method", "note",
         "payment_type")),
    "warehouse-results": ("api_v1.WarehousePayment",
        ("date", "amount", "returned_packs", "method", "note",
         "payment_type")),
}


_TWO_PARTY = {"production-handovers", "finished-handovers",
              "sales-handovers", "direct-sales-issues",
              "money-handovers", "money-handovers-amount",
              "bran-collections", "warehouse-deliveries"}


def _correction_parties(resource, target):
    sender = receiver = None
    for name in ("sender_id", "sent_by_id", "recorded_by_id",
                 "created_by_id", "officer_id", "issued_by_id"):
        if getattr(target, name, None):
            sender = getattr(target, name); break
    for name in ("receiver_id", "recipient_id", "confirmed_by_id",
                 "received_by_id"):
        if getattr(target, name, None):
            receiver = getattr(target, name); break
    if resource.startswith("money-handovers"):
        sender = target.sender_id; receiver = target.recipient_id
    if resource == "bran-collections":
        sender = target.recorded_by_id; receiver = target.confirmed_by_id
    if resource in ("team-results", "sales-results",
                    "warehouse-payments", "warehouse-results"):
        sender = getattr(target, "recorded_by_id", None)
        receiver = None
        return sender, receiver
    if resource == "sales-handovers":
        # To Company: goods issued to the GM/company. The other party
        # is the GM recipient, so discussed/stance flows reach him.
        return target.sent_by_id, target.recipient_id
    if resource in ("reported-sales", "direct-sales", "milling-records",
                    "packaging-records", "raw-receipts", "bran-receipts",
                    "expenses", "distributions", "cleaning-jobs",
                    "warehouse-deliveries"):
        sender = getattr(target, "recorded_by_id", None) or sender
        if resource != "warehouse-deliveries":
            receiver = None
    return sender, receiver


def _used_onward(resource, target, proposed):
    """Used/sold/sent-onward breakdown for MD (Sarah items 25-32)."""
    out = {"resource": resource, "proposed_fields": proposed or {},
           "used_onward": None, "receiver_available": None,
           "accepted_qty": None, "would_go_negative": False,
           "shortfall": None, "breakdown": {}}
    try:
        def _sum(model, field, **kw):
            return model.objects.filter(**kw).aggregate(
                s=Sum(field))["s"] or 0
        accepted = used = available = None
        if resource == "production-handovers":
            accepted = target.received_bags or 0
            available = _sum(_model("bag_stock.ProductionHolding"),
                             "bags", material=target.material)
        elif resource == "finished-handovers":
            accepted = target.received_packs or 0
            available = _sum(_model("bag_stock.FinishedStoreStock"),
                             "packs", material=target.material)
        elif resource in ("sales-handovers", "direct-sales-issues"):
            accepted = target.received_packs or 0
            available = (_sum(_model("bag_stock.SalesManagerStock"),
                              "packs", officer_id=target.recipient_id,
                              material=target.material)
                         if target.recipient_id else 0)
        elif resource == "warehouse-deliveries":
            accepted = target.received_quantity or 0
            available = _sum(_model("bag_stock.FinishedStoreStock"),
                             "packs", material=target.material_type)
        elif resource.startswith("money-handovers"):
            accepted = float(target.amount or 0)
            from .gaps import money_received_total as _mrt2
            received = float(_mrt2(target.pk))
            out["breakdown"] = {
                "sent": str(target.amount), "received": str(received),
                "remaining": str(accepted - received)}
            used = received; available = accepted - received
        elif resource == "milling-records":
            accepted = float(target.powder_kg or 0)
            held = _model("bag_stock.PowderHolding").objects.filter(
                officer_id=target.officer_id,
                material=target.material).first()
            available = float(held.kg) if held and held.kg is not None else 0
        elif resource == "bran-collections":
            accepted = target.confirmed_bags or 0
            available = bran_balance(target.material)
        elif resource == "reported-sales":
            accepted = target.packs or 0
            available = _sum(_model("bag_stock.SalesManagerStock"),
                             "packs", officer_id=target.recorded_by_id,
                             material=target.material)
        if accepted is not None:
            if used is None:
                used = max(accepted - available, 0)
            out["accepted_qty"] = accepted
            out["used_onward"] = used
            out["receiver_available"] = available
            out["breakdown"].update({
                "accepted": accepted, "used_onward": used,
                "receiver_available": available})
            for key in ("bags", "packs", "quantity", "amount",
                        "powder_kg", "qty_sold", "qty_given",
                        "issued_bags", "num_bags", "qty_sacks"):
                if proposed and key in proposed:
                    try:
                        new_val = float(proposed[key])
                    except (TypeError, ValueError):
                        continue
                    if new_val < used:
                        out["would_go_negative"] = True
                        out["shortfall"] = used - new_val
    except Exception as exc:
        out["breakdown"] = {"error": str(exc)}
    return out


def _name_of(uid):
    if not uid:
        return ""
    u = A.user_model().objects.filter(pk=uid).first()
    if u is None:
        return ""
    return (getattr(u, "full_name", "") or u.username or "").strip()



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
               CORRECTION_WHITELIST.get(c.resource, (None, ()))[1]),
           "proposed_fields": c.proposed_fields or {},
           "proposed": c.proposed_fields or {},
           "correct_figure": c.proposed_fields or {},
           "discussed_with_receiver": bool(c.discussed_with_receiver),
           "discussed_with_other_party": bool(c.discussed_with_receiver),
           "discussed": bool(c.discussed_with_receiver),
           "requested_by_name": _name_of(c.requested_by_id),
           "other_party_id": c.other_party_id,
           "other_party_name": _name_of(c.other_party_id),
           "decided_by_name": _name_of(c.decided_by_id),
           "md_decision": ({"decision": c.status,
                            "decided_by": c.decided_by_id,
                            "decided_by_name": _name_of(c.decided_by_id),
                            "decided_at": c.decided_at.isoformat()
                            if c.decided_at else None,
                            "note": c.decision_note}
                           if c.decided_by_id else None),
           "receiver_stance": c.receiver_stance,
           "receiver_reason": c.receiver_reason,
           "receiver_decided_at": c.receiver_decided_at.isoformat()
           if c.receiver_decided_at else None,
           "applied_by_name": _name_of(c.applied_by_id)}
    target = _correction_target(c)
    if target is not None:
        try:
            out["record"] = serialize(target, role)
        except Exception:
            out["record"] = {"id": c.record_id}
        out["record_reference"] = (out.get("record") or {}).get(
            "reference") or f"{c.resource} #{c.record_id}"
        out["reference"] = out["record_reference"]
        _pf = c.proposed_fields or {}
        out["field"] = ", ".join(str(k) for k in _pf.keys()) or None
        out["what"] = out["field"]
        out["used_onward"] = _used_onward(
            c.resource, target, c.proposed_fields or {})
        _uo = out["used_onward"] or {}
        out["used_onward_quantity"] = _uo.get("used_onward")
        out["receiver_available"] = _uo.get("receiver_available")
        out["available_after"] = _uo.get("receiver_available")
        out["would_go_negative"] = bool(_uo.get("would_go_negative"))
    return out


def _correction_apply(request, ep, user, role, data, c):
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
    if isinstance(data.get("fields"), dict):
        fields_in = dict(data["fields"])
    elif isinstance(data.get("proposed_fields"), dict):
        fields_in = {k: v for k, v in data["proposed_fields"].items()
                     if k not in ("correct_figure", "value")}
    else:
        fields_in = {k: v for k, v in data.items()
                     if k not in ("fields", "proposed_fields",
                                  "proposed", "correct_figure",
                                  "reason")}
    _label, allowed = CORRECTION_WHITELIST[c.resource]
    # Bound to the MD-approved correct figure: applying a
    # different figure is refused.
    _proposed = c.proposed_fields or {}
    if _proposed:
        if not fields_in:
            fields_in = dict(_proposed)
        else:
            def _same(_a, _b):
                if str(_a) == str(_b):
                    return True
                try:
                    return Decimal(str(_a)) == Decimal(str(_b))
                except Exception:
                    return False
            for _k, _v in fields_in.items():
                if _k not in _proposed or not _same(_v, _proposed[_k]):
                    return err(422, "not_approved_figure",
                               "Apply the correct figure the MD "
                               "approved.",
                               {_k: ["Not the approved figure."]})
            fields_in = {**_proposed, **fields_in}
    bad = [k for k in fields_in if k not in allowed]
    if bad or not fields_in:
        return err(422, "validation_failed",
                   "That part of the record cannot be corrected.",
                   {k: ["Not editable."] for k in bad} or
                   {"fields": ["Say what to change."]})
    target = _correction_target(c)
    if target is None:
        return err(404, "not_found", "Record not found.")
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
            "sales_manager", target.material, _label, target.date)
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
                row.packs = row.packs - delta_packs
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
            target.product_size or "10kg", target.date)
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
                row.packs = row.packs - delta_qty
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
            prow.packs = prow.packs - delta_received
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
            row.packs = row.packs - delta_given
            row.save(update_fields=["packs"])
    elif c.resource == "milling-records":
        # Flour + production bags actually move (no-acceptance
        # adjustment); refuse if flour was already packaged.
        if "powder_kg" in fields_in or "bags" in fields_in:
            Powder = _model("bag_stock.PowderHolding")
            Hold = _model("bag_stock.ProductionHolding")
            prow, _ = Powder.objects.get_or_create(
                officer_id=target.officer_id, material=target.material)
            delta_kg = dec(target.powder_kg) - dec(before["powder_kg"])
            if prow.kg is None:
                return err(422, "unknown_balance",
                           "Flour held is unknown for this officer; "
                           "it cannot be corrected safely.",
                           {"powder_kg": ["Unknown balance."]})
            if prow.kg + delta_kg < 0:
                return err(422, "insufficient_balance",
                           "Flour already packaged; correcting "
                           "would go negative.",
                           {"held": [str(prow.kg)],
                            "requested": [str(-delta_kg)]})
            delta_bags = int(target.bags) - int(before["bags"])
            hrow, _ = Hold.objects.get_or_create(
                officer_id=target.officer_id, material=target.material)
            if hrow.bags - delta_bags < 0:
                return err(422, "insufficient_balance",
                           "Production bags already used onward.",
                           {"held": [str(hrow.bags)],
                            "requested": [str(delta_bags)]})
            prow.kg = prow.kg + delta_kg
            prow.save(update_fields=["kg"])
            hrow.bags = hrow.bags - delta_bags
            hrow.save(update_fields=["bags"])
    elif c.resource == "cleaning-jobs" and "issued_bags" in fields_in:
        delta_issued = int(target.issued_bags) - int(before["issued_bags"])
        if delta_issued:
            Position = _model("bag_stock.BagPosition")
            raw, _ = Position.objects.get_or_create(
                material=target.material, location="raw_store")
            cleaning, _ = Position.objects.get_or_create(
                material=target.material, location="cleaning")
            if raw.bags - delta_issued < 0 or \
                    cleaning.bags + delta_issued < 0:
                return err(422, "insufficient_balance",
                           "Bags already moved onward; correcting "
                           "would go negative.",
                           {"held": [str(cleaning.bags)],
                            "requested": [str(-delta_issued)]})
            raw.bags -= delta_issued; raw.save(update_fields=["bags"])
            cleaning.bags += delta_issued
            cleaning.save(update_fields=["bags"])
    elif c.resource == "production-handovers" and "bags" in fields_in:
        new_bags = int(target.bags)
        received = int(before.get("received_bags") or 0)
        if new_bags < received:
            # Accepted part shrinks: receiver holding must cover it.
            Hold = _model("bag_stock.ProductionHolding")
            hrow, _ = Hold.objects.get_or_create(
                officer_id=target.recipient_id, material=target.material)
            delta_received = new_bags - received
            if hrow.bags + delta_received < 0:
                return err(422, "insufficient_balance",
                           "Bags already milled; correcting would "
                           "go negative.",
                           {"held": [str(hrow.bags)],
                            "requested": [str(-delta_received)]})
            hrow.bags += delta_received
            hrow.save(update_fields=["bags"])
            Position = _model("bag_stock.BagPosition")
            pos, _ = Position.objects.get_or_create(
                material=target.material, location="clean_store")
            pos.bags -= delta_received
            pos.save(update_fields=["bags"])
            updates["received_bags"] = new_bags
    elif c.resource in ("sales-handovers", "direct-sales-issues") \
            and "packs" in fields_in:
        new_packs = int(target.packs)
        received = int(before.get("received_packs") or 0)
        if new_packs < received:
            Stock = _model("bag_stock.SalesManagerStock")
            row, _ = Stock.objects.get_or_create(
                officer_id=target.recipient_id,
                material=target.material,
                pack_size_kg=target.pack_size_kg)
            delta_received = new_packs - received
            if row.packs + delta_received < 0:
                return err(422, "insufficient_balance",
                           "Packs already sold or sent onward; "
                           "correcting would go negative.",
                           {"held": [str(row.packs)],
                            "requested": [str(-delta_received)]})
            row.packs += delta_received
            row.save(update_fields=["packs"])
            Store = _model("bag_stock.FinishedStoreStock")
            srow, _ = Store.objects.get_or_create(
                material=target.material,
                pack_size_kg=target.pack_size_kg)
            srow.packs -= delta_received
            srow.save(update_fields=["packs"])
            updates["received_packs"] = new_packs
    elif c.resource.startswith("money-handovers") \
            and "amount" in fields_in:
        # Money amount correction: never below what the receiver
        # already accepted; balances derive from amount/receipts.
        from .gaps import money_received_total as _mrt
        received_money = _mrt(target.pk)
        if dec(target.amount) < received_money:
            return err(422, "insufficient_balance",
                       "Receiver already accepted more than the "
                       "correct figure; reverse acceptance instead.",
                       {"held": [str(received_money)],
                        "requested": [str(target.amount)]})
        updates["version"] = (getattr(target, "version", 1) or 1) + 1
    elif c.resource == "bran-collections" and "bags" in fields_in:
        new_bags = int(target.bags)
        confirmed = int(before.get("confirmed_bags") or 0)
        if new_bags < confirmed:
            if bran_balance(target.material) - (confirmed - new_bags) < 0:
                return err(422, "insufficient_balance",
                           "Bran already sold; correcting would "
                           "go negative.",
                           {"held": [str(bran_balance(target.material))],
                            "requested": [str(confirmed - new_bags)]})
            updates["confirmed_bags"] = new_bags
            BrandSale = _model("production.BrandSale")
            for sale in BrandSale.objects.filter(
                    collection_id=target.pk):
                sale.qty_sacks = new_bags
                sale.save(update_fields=["qty_sacks"])
    elif c.resource == "bran-receipts" and "qty_sacks" in fields_in:
        delta_sacks = int(target.qty_sacks) - int(before["qty_sacks"])
        if bran_balance(target.material_type) + delta_sacks < 0:
            return err(422, "insufficient_balance",
                       "Bran already sold; correcting would go "
                       "negative.",
                       {"held": [str(bran_balance(
                           target.material_type))],
                        "requested": [str(-delta_sacks)]})
    elif c.resource == "warehouse-deliveries" \
            and "quantity" in fields_in:
        new_qty = int(target.quantity)
        received = int(before.get("received_quantity") or 0)
        if new_qty < received:
            Store = _model("bag_stock.FinishedStoreStock")
            row, _ = Store.objects.get_or_create(
                material=target.material_type, pack_size_kg=10)
            delta_received = new_qty - received
            if row.packs + delta_received < 0:
                return err(422, "insufficient_balance",
                           "Packs already sent onward; correcting "
                           "would go negative.",
                           {"held": [str(row.packs)],
                            "requested": [str(-delta_received)]})
            row.packs += delta_received
            row.save(update_fields=["packs"])
            updates["received_quantity"] = new_qty
    elif c.resource in ("team-results", "sales-results"):
        # Cap: corrected sold+returned cannot exceed what the
        # member still holds plus this result's old sold+returned
        # (the old figure is already consumed from remaining).
        from .team_sales import member_goods
        _remaining = member_goods(target.sales_person_id).get(
            target.material_type, Decimal("0"))
        _old_qty = int(before.get("qty_sold") or 0) + int(
            before.get("qty_returned") or 0)
        _new_qty = int(target.qty_sold) + int(target.qty_returned)
        if Decimal(_new_qty) > _remaining + Decimal(_old_qty):
            return err(422, "insufficient_balance",
                       "Team member does not hold that many packs.",
                       {"qty_sold": [
                           f"Member holds {_remaining} plus the "
                           f"old {_old_qty} on this result."],
                        "held": [str(_remaining + _old_qty)],
                        "requested": [str(_new_qty)]})
        _gross = (dec(target.unit_price, Decimal("0"))
                  * int(target.qty_sold)).quantize(Decimal("0.01"))
        _comm = (_gross * dec(target.commission_pct, Decimal("0"))
                 / Decimal("100")).quantize(Decimal("0.01"))
        _net = _gross - _comm
        if dec(target.amount_returned, Decimal("0")) > _net:
            return err(422, "validation_failed",
                       "Money returned is more than the company due.",
                       {"amount_returned": [
                           f"Company due is {_net}."]})
        # Returned packs move SM stock by the delta.
        _delta_returned = int(target.qty_returned) - int(
            before.get("qty_returned") or 0)
        if _delta_returned:
            Stock = _model("bag_stock.SalesManagerStock")
            row, _ = Stock.objects.get_or_create(
                officer_id=target.recorded_by_id,
                material=target.material_type,
                pack_size_kg=Decimal("10"))
            if row.packs + _delta_returned < 0:
                return err(422, "insufficient_balance",
                           "Returned packs already sold onward.",
                           {"held": [str(row.packs)],
                            "requested": [str(-_delta_returned)]})
            row.packs += _delta_returned
            row.save(update_fields=["packs"])
        updates.update({"gross_value": _gross,
                        "commission_amount": _comm,
                        "net_due_to_company": _net})
    elif c.resource in ("warehouse-payments", "warehouse-results"):
        # Cap: corrected amount cannot exceed what the warehouse
        # still owes plus this result's old amount (already paid).
        from .contract_b import warehouse_account_rows
        from .changes_20261230 import warehouse_key
        _owe = None
        for _acct in warehouse_account_rows():
            if target.warehouse_ref_id and \
                    _acct.get("warehouse_id") == target.warehouse_ref_id:
                _owe = dec((_acct.get("by_material") or {}).get(
                    target.material, {}).get("owe"), Decimal("0")) \
                    if target.material in MATERIALS else dec(
                        _acct.get("owe"), Decimal("0"))
                break
            if not target.warehouse_ref_id and \
                    _acct.get("warehouse_key") == warehouse_key(
                        target.warehouse_name):
                _owe = dec((_acct.get("by_material") or {}).get(
                    target.material, {}).get("owe"), Decimal("0")) \
                    if target.material in MATERIALS else dec(
                        _acct.get("owe"), Decimal("0"))
                break
        if _owe is not None:
            _cap = _owe + dec(before.get("amount"), Decimal("0"))
            if dec(target.amount, Decimal("0")) > _cap:
                return err(422, "validation_failed",
                           "More than the warehouse owes.",
                           {"amount": [
                               f"Warehouse owes {_owe} plus the "
                               f"old {before.get('amount')} on "
                               "this result."]})
        _price = dec(getattr(target, "unit_price", None), Decimal("0"))
        if _price > 0:
            updates["sold_packs"] = (
                dec(target.amount, Decimal("0")) / _price)
    elif c.resource == "bran-collections" and "amount_paid" in fields_in:
        _paid = dec(target.amount_paid, Decimal("0"))
        _expected = dec(getattr(target, "total_amount", None),
                        Decimal("0"))
        if not _expected:
            return err(422, "validation_failed",
                       "Enter the total for this bran sale first.",
                       {"total_amount": ["Total not recorded."]})
        if _paid > _expected:
            return err(422, "validation_failed",
                       "More than the total.",
                       {"amount_paid": [f"Total is {_expected}."]})
        if _expected > 0:
            updates["payment_status"] = (
                "full" if _paid >= _expected else "partial")
        Sale = _model("production.BrandSale")
        if target.payment_method == "transfer":
            Sale.objects.filter(collection_id=target.pk).update(
                amount_cash=Decimal("0"), amount_transfer=_paid)
        else:
            Sale.objects.filter(collection_id=target.pk).update(
                amount_cash=_paid, amount_transfer=Decimal("0"))
    elif c.resource == "direct-sales" and (
            "amount_received_cash" in fields_in
            or "amount_received_transfer" in fields_in):
        _paid = (dec(target.amount_received_cash, Decimal("0"))
                 + dec(target.amount_received_transfer, Decimal("0")))
        _total = dec(getattr(target, "total_sale_value", None),
                     Decimal("0")) or dec(
                         getattr(target, "expected_company_amount", None),
                         Decimal("0"))
        if _total > 0:
            updates["balance"] = max(Decimal("0"), _total - _paid)
            updates["payment_type"] = (
                "full" if _paid >= _total else "partial")
    elif c.resource == "reported-sales" and "amount_paid" in fields_in:
        _paid = dec(target.amount_paid, Decimal("0"))
        _total = dec(target.total, Decimal("0"))
        updates["payment_status"] = (
            "full" if _total > 0 and _paid >= _total else "partial")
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
    _other = (A.user_model().objects.filter(pk=c.other_party_id).first()
              if c.other_party_id else None)
    _notify("correction_applied", actor=user, sender=user,
            receiver=_other or user,
            extra_users=(_other,) if _other else (),
            extra_roles=("md",),
            reference=f"api:record_correction:{c.pk}",
            dedupe_suffix="applied",
            payload={"resource": c.resource, "record_id": c.record_id,
                     "correction_id": c.pk, "reason": c.reason,
                     "old_values": old,
                     "new_values": c.new_values,
                     "requested_by_name": _name_of(c.requested_by_id),
                     "other_party_name": _name_of(c.other_party_id),
                     "decided_by_name": _name_of(c.decided_by_id)})
    return ok(_correction_out(c, role, user))


def corrections(request, ep, user, role, data, pid):
    path, method = ep["path"], ep["method"]
    if path == "/api/v1/record-corrections/" and method == "POST":
        resource = str(data.get("resource") or "").strip()
        resource = {"bran/receipts": "bran-receipts",
                    "bran/collections": "bran-collections",
                    "bran_receipts": "bran-receipts",
                    "bran_collections": "bran-collections"}.get(
                        resource, resource)
        record_id = data.get("record_id", data.get("id"))
        change = str(data.get("requested_change") or data.get("change") or
                     data.get("description") or "").strip()
        if role == "production" and resource.startswith("bran"):
            return err(403, "forbidden_role",
                       "Production does not handle bran.")
        fields = {}
        if resource not in CORRECTION_WHITELIST:
            fields["resource"] = ["This record type cannot be corrected here."]
        if not str(record_id or "").isdigit():
            fields["record_id"] = ["Say which record to correct."]
        if not change:
            fields["requested_change"] = ["Write what you want to change."]
        # Sarah items 25-32: reason + structured correct figure are
        # required; two-party records need the discussed tick.
        reason = str(data.get("reason") or "").strip()
        if not reason:
            fields["reason"] = ["Write the reason for this correction."]
        # App payload merges: proposed_fields{figure, correct_figure}
        # + proposed{figure} + correct_figure{field,value}. Normalise
        # to the plain whitelist dict; alias keys never stored.
        proposed = {}
        for _src in ("proposed_fields", "proposed", "correct_fields",
                     "fields"):
            if isinstance(data.get(_src), dict):
                for _k, _v in data[_src].items():
                    if _k not in ("correct_figure", "value", "field"):
                        proposed[_k] = _v
                    elif _k == "correct_figure" and not isinstance(
                            _v, dict):
                        proposed.setdefault("_correct_figure_value", _v)
                    elif _k == "value":
                        proposed.setdefault("_correct_figure_value", _v)
        _cf = data.get("correct_figure")
        if isinstance(_cf, dict):
            if _cf.get("field") not in (None, "") \
                    and _cf.get("value") not in (None, ""):
                proposed[str(_cf["field"])] = _cf["value"]
            elif _cf.get("value") not in (None, ""):
                proposed.setdefault("_correct_figure_value",
                                    _cf["value"])
        elif _cf not in (None, ""):
            proposed.setdefault("_correct_figure_value", _cf)
        _primary = {
            "milling-records": "bags", "packaging-records": "packs",
            "cleaning-jobs": "issued_bags",
            "production-handovers": "bags",
            "finished-handovers": "packs", "sales-handovers": "packs",
            "expenses": "amount", "reported-sales": "packs",
            "money-handovers": "amount",
            "money-handovers-amount": "amount",
            "bran-collections": "bags", "raw-receipts": "num_bags",
            "direct-sales": "qty_sold", "distributions": "qty_given",
            "warehouse-deliveries": "quantity",
            "bran-receipts": "qty_sacks", "team-results": "amount_returned",
            "sales-results": "amount_returned",
            "warehouse-payments": "amount",
            "warehouse-results": "amount"}.get(resource)
        if "_correct_figure_value" in proposed:
            _val = proposed.pop("_correct_figure_value")
            if _primary and _primary not in proposed:
                proposed[_primary] = _val
        # Field-name aliases the app may send for the same figure.
        for _alias, _canon in (
                ("clean_bags", "issued_bags"),
                ("bags", "qty_sacks"), ("bags", "num_bags"),
                ("packs", "qty_sold"), ("quantity", "packs"),
                ("quantity", "bags"), ("total", "amount")):
            if _alias in proposed \
                    and resource in CORRECTION_WHITELIST \
                    and _canon in CORRECTION_WHITELIST[resource][1] \
                    and _alias not in CORRECTION_WHITELIST[resource][1]:
                proposed.setdefault(_canon, proposed.pop(_alias))
                proposed.pop(_alias, None)
        if proposed.get("source") == "sales_manager":
            proposed["source"] = "sales_manager_money"
        if proposed.get("source") == "bran":
            proposed["source"] = "bran_money"
        if not proposed:
            proposed = None
        if not proposed:
            fields["proposed_fields"] = [
                "Enter the correct figure."]
        elif resource in CORRECTION_WHITELIST:
            _bad = [k for k in proposed
                    if k not in CORRECTION_WHITELIST[resource][1]]
            if _bad:
                fields["proposed_fields"] = [
                    f"That part cannot be corrected: {', '.join(_bad)}."]
        discussed = data.get("discussed_with_receiver")
        if discussed is None:
            discussed = data.get("discussed_with_other_party")
        if discussed is None:
            discussed = data.get("discussed")
        # Discussed tick is sender-only (checked below once parties
        # are known): the receiver asking needs no tick.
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
            "expenses": ("md",),  # MD-recorded; GM sees no expenses
            "reported-sales": ("sales_manager",),
            "money-handovers": ("sales_manager", "gm"),
            "money-handovers-amount": ("sales_manager", "gm"),
            "bran-collections": ("raw_store",),
            "bran-receipts": ("raw_store",),
            "raw-receipts": ("raw_store",),
            "direct-sales": ("gm",),
            "distributions": ("sales_manager",),
            "warehouse-deliveries": ("finished_store",),
            "team-results": ("sales_manager",),
            "sales-results": ("sales_manager",),
            "warehouse-payments": ("md", "gm"),
            "warehouse-results": ("md", "gm"),
        }.get(resource, ())
        _parties = {getattr(target, a, None) for a in
                    ("recorded_by_id", "sent_by_id", "sender_id",
                     "recipient_id", "officer_id", "issued_by_id",
                     "received_by_id", "owner_id", "created_by_id")}
        if user.pk not in _parties and role not in _owning:
            return err(403, "forbidden_role",
                       "Only the staff member who owns this record can "
                       "ask for a correction.")
        # Pre-acceptance: sender edits directly, no MD correction.
        _status = getattr(target, "status", "")
        _accepted_qty = (getattr(target, "received_bags", None)
                         or getattr(target, "received_packs", None)
                         or getattr(target, "received_quantity", None)
                         or getattr(target, "confirmed_bags", None) or 0)
        if resource in _TWO_PARTY and _status in (
                "pending", "awaiting_confirmation") and not _accepted_qty:
            return err(409, "edit_before_acceptance",
                       "This has not been accepted yet. The sender can "
                       "edit it directly; the receiver will see the "
                       "latest figure.",
                       {"status": [_status]})
        # Duplicate open correction blocked.
        if RecordCorrection.objects.filter(
                resource=resource, record_id=int(record_id),
                status__in=("pending", "approved")).exists():
            return err(409, "duplicate_open_correction",
                       "A correction for this record is already open.")
        _sender_id, _receiver_id = _correction_parties(resource, target)
        if resource in _TWO_PARTY and user.pk == _sender_id \
                and _receiver_id and _receiver_id != user.pk \
                and discussed is not True \
                and str(discussed).lower() not in ("true", "1", "yes"):
            return err(422, "validation_failed", "Check the fields.",
                       {"discussed_with_receiver": [
                           "Tick that you discussed this with the "
                           "receiver."]})
        _other_id = (_receiver_id if user.pk == _sender_id
                     else _sender_id if user.pk == _receiver_id
                     else _receiver_id or _sender_id)
        if _other_id == user.pk:
            _other_id = None
        _old_snapshot = {
            k: (str(getattr(target, k))
                if getattr(target, k, None) is not None else None)
            for k in (proposed or {})}
        c = RecordCorrection.objects.create(
            requested_by_id=user.pk, resource=resource,
            record_id=int(record_id), requested_change=change,
            reason=reason, proposed_fields=proposed or {},
            discussed_with_receiver=bool(
                discussed is True
                or str(discussed).lower() in ("true", "1", "yes")),
            other_party_id=_other_id, old_values=_old_snapshot)
        _other = (A.user_model().objects.filter(pk=_other_id).first()
                  if _other_id else None)
        _notify("correction_requested", actor=user, sender=user,
                receiver=_other or user,
                extra_users=(_other,) if _other else (),
                extra_roles=("md",), reference=f"api:record_correction:{c.pk}",
                dedupe_suffix="requested",
                payload={"resource": resource, "record_id": c.record_id,
                         "correction_id": c.pk, "reason": reason,
                         "proposed_fields": proposed or {},
                         "old_values": _old_snapshot})
        return ok(_correction_out(c, role, user), 201)
    if path == "/api/v1/record-corrections/" and method == "GET":
        qs = RecordCorrection.objects.all()
        if role != "md":
            from django.db.models import Q as _Q
            qs = qs.filter(_Q(requested_by_id=user.pk)
                           | _Q(other_party_id=user.pk))
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        return ok([_correction_out(c, role, user) for c in qs[:200]])
    c = RecordCorrection.objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if c is None:
        return err(404, "not_found", "Correction request not found.")
    if path == "/api/v1/record-corrections/{id}/" and method == "GET":
        if role != "md" and user.pk not in (
                c.requested_by_id, c.other_party_id):
            return err(403, "forbidden_role", "This request is not yours.")
        return ok(_correction_out(c, role, user))
    if path in ("/api/v1/record-corrections/{id}/receiver-stance/",
                "/api/v1/record-corrections/{id}/receiver-decision/") \
            and method == "POST":
        # Receiver stance (Sarah items 25-32): agree, reject, or
        # reverse-acceptance returning goods/money to the sender.
        if user.pk != c.other_party_id:
            return err(403, "forbidden_role",
                       "Only the other party can give their stance.")
        if c.status not in ("pending", "approved"):
            return err(409, "invalid_transition",
                       f"Request is already {c.status}.")
        stance = str(data.get("stance") or data.get("decision")
                     or "").lower()
        if stance not in ("agree", "agreed", "reject", "rejected",
                          "reverse", "reverse_acceptance",
                          "reverse-acceptance"):
            return err(422, "validation_failed", "Check the fields.",
                       {"stance": ["Choose agree, reject or reverse."]})
        reason = str(data.get("reason") or "").strip()
        if stance.startswith("reverse") or stance.startswith("reject"):
            if not reason:
                return err(422, "validation_failed", "Check the fields.",
                           {"reason": ["Write the reason."]})
        c.receiver_stance = stance
        c.receiver_reason = reason
        c.receiver_decided_at = timezone.now()
        if stance.startswith("reverse"):
            from .handover_ops import reverse_acceptance
            from . import enforcement as _E
            _res_map = {"money-handovers-amount": "money-handovers"}
            try:
                reverse_acceptance(
                    _res_map.get(c.resource, c.resource), c.record_id,
                    {"reason": reason}, user, role)
            except _E.ApiError as e:
                return err(e.status, e.code, e.message, e.fields)
            c.decision_note = ("Reverse acceptance waiting for MD: "
                               + reason[:400])
        c.save()
        requester = A.user_model().objects.filter(
            pk=c.requested_by_id).first()
        _notify("correction_decided", actor=user, sender=user,
                receiver=requester,
                extra_users=(requester,) if requester else (),
                extra_roles=("md",),
                reference=f"api:record_correction:{c.pk}",
                dedupe_suffix=f"stance:{stance}",
                payload={"resource": c.resource, "record_id": c.record_id,
                         "correction_id": c.pk, "stance": stance,
                         "reason": reason})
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
        _other = (A.user_model().objects.filter(pk=c.other_party_id).first()
                  if c.other_party_id else None)
        _notify("correction_decided", actor=user, sender=requester,
                receiver=requester,
                extra_users=tuple(x for x in (requester, _other) if x),
                reference=f"api:record_correction:{c.pk}",
                dedupe_suffix=c.status,
                payload={"resource": c.resource, "record_id": c.record_id,
                         "correction_id": c.pk, "decision": c.status,
                         "reason": c.reason,
                         "proposed_fields": c.proposed_fields or {}})
        return ok(_correction_out(c, role, user))
    if path == "/api/v1/record-corrections/{id}/apply/" and method == "PATCH":
        # Whole apply atomic: stock/money moves + record update +
        # correction status commit together or not at all.
        class _Rollback(Exception):
            pass
        _resp = None
        try:
            with transaction.atomic():
                _resp = _correction_apply(request, ep, user, role, data, c)
                if _resp.status_code >= 400:
                    raise _Rollback()
        except _Rollback:
            pass
        return _resp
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
    from .target_rewards import bonus_amount as _bonus_amount
    if _bonus_amount(target) <= 0:
        return err(422, "validation_failed",
                   "No reward amount is set on this target.",
                   {"reward_amount": ["Set a reward amount first."]})
    if not target_progress(target)["target_hit"]:
        return err(422, "target_not_reached",
                   "The target has not been hit in its period yet.",
                   {"target": ["Not reached yet."]})
    target.reward_amount = _bonus_amount(target)
    target.reward_status = "paid"
    target.reward_paid_by_id = user.pk
    target.reward_paid_at = timezone.now()
    if not target.target_hit_at:
        target.target_hit_at = target.reward_paid_at
    target.reward_note = str(data.get("note") or "")[:300]
    target.save(update_fields=["reward_amount", "reward_status", "reward_paid_by",
                               "reward_paid_at", "target_hit_at",
                               "reward_note"])
    seller = A.user_model().objects.filter(
        pk=target.sales_manager_id).first()
    _notify("target_reward_paid", actor=user, sender=user, receiver=seller,
            extra_users=(seller,) if seller else (), extra_roles=("md",),
            reference=f"pricing:sales_target:{target.pk}",
            dedupe_suffix="reward_paid",
            payload={"resource": "targets", "record_id": target.pk,
                     "target_id": target.pk})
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
