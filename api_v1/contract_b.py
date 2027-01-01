"""Contract 2026-12-30b server endpoints.

Warehouses (MD-added, picker), warehouse results + Pending returns,
labour accrual/payments, one commission % per Sales Manager, bran
follow-up payments, Records History export. Figures are computed
from records only; unknown stays None, never an invented zero.
"""
import csv
import io
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.apps import apps
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

CENT = Decimal("0.01")
D0 = Decimal("0")
MATERIALS = ("maize", "wheat")


def err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message,
                         "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}
    body.update(extra)
    return JsonResponse(body, status=status)


def dec(value, default=None):
    if value in (None, ""):
        return default
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default
    return out if out.is_finite() else default


def money(value):
    if value is None:
        return None
    return format(Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP), "f")


PACK_Q = Decimal("0.0000000001")  # packs sold kept to 10dp (2026-12-30f)


def qty_str(value):
    if value is None:
        return None
    d = Decimal(value)
    return format(d.normalize(), "f") if d == d.to_integral_value() \
        else format(d.quantize(PACK_Q, rounding=ROUND_HALF_UP).normalize(),
                    "f")


def packs_from_money(amount, price):
    """Money-first warehouse packs sold (Sarah 2026-12-30f): exact
    Decimal money / MD warehouse price snapshot, kept to 10 decimal
    places (half-up) so part money gives part packs, e.g.
    85,000 / 8,500 = 10 packs and 4,250 / 8,500 = 0.5 packs. The
    unpaid remainder stays as packs still with the warehouse plus
    money outstanding; nothing is rounded to whole packs."""
    if not price:
        return None
    return (Decimal(amount) / Decimal(price)).quantize(
        PACK_Q, rounding=ROUND_HALF_UP)


def _m(label):
    try:
        return apps.get_model(label)
    except Exception:
        return None


def _notify(event, **kw):
    try:
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        return None


def _name(user):
    return getattr(user, "full_name", "") or getattr(user, "username", "") or ""


def _int_field(data, keys, field, fields, default=None, minimum=0):
    raw = next((data[k] for k in keys if data.get(k) not in (None, "")), None)
    if raw is None:
        if default is not None:
            return default
        fields[field] = ["Enter a whole number."]
        return None
    d = dec(raw)
    if d is None or d != d.to_integral_value() or d < minimum:
        fields[field] = ["Enter a whole number"
                         + (f" of {minimum} or more." if minimum else ".")]
        return None
    return int(d)


# ------------------------------------------------------------ warehouses
def warehouse_out(w):
    return {"id": w.pk, "warehouse_id": w.pk, "name": w.name,
            "state": w.state or "", "active": bool(w.is_active),
            "is_active": bool(w.is_active),
            "created_at": w.created_at.isoformat() if w.created_at else None}


def warehouses(request, ep, user, role, params, data):
    Warehouse = _m("finished_store.Warehouse")
    method = ep["method"]
    if method == "GET" and not params.get("id"):
        qs = Warehouse.objects.all().order_by("name")
        if str(request.GET.get("active") or "").lower() in ("1", "true", "yes"):
            qs = qs.filter(is_active=True)
        rows = [warehouse_out(w) for w in qs]
        return ok(rows, count=len(rows))
    if method == "GET":
        w = Warehouse.objects.filter(pk=params["id"]).first() \
            if str(params.get("id") or "").isdigit() else None
        if w is None:
            return err(404, "not_found", "Warehouse not found.")
        return ok(warehouse_out(w))
    # Writes are MD only (contract), whatever the registry row says.
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the Managing Director adds or changes warehouses.")
    if method == "POST":
        name = str(data.get("name") or data.get("warehouse_name") or "").strip()
        state = str(data.get("state") or "").strip()
        fields = {}
        if not name:
            fields["name"] = ["Enter the warehouse name."]
        if not state:
            fields["state"] = ["Enter the state."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        if Warehouse.objects.filter(name__iexact=name).exists():
            return err(422, "validation_failed",
                       "That warehouse already exists.",
                       {"name": ["A warehouse with this name exists."]})
        w = Warehouse.objects.create(
            name=name[:200], state=state[:100],
            is_active=data.get("active", data.get("is_active", True)) is not False,
            created_by=user)
        return ok(warehouse_out(w), 201)
    if method == "PATCH":
        w = Warehouse.objects.filter(pk=params["id"]).first() \
            if str(params.get("id") or "").isdigit() else None
        if w is None:
            return err(404, "not_found", "Warehouse not found.")
        if data.get("name") not in (None, ""):
            name = str(data["name"]).strip()
            if Warehouse.objects.filter(name__iexact=name).exclude(pk=w.pk).exists():
                return err(422, "validation_failed",
                           "That warehouse already exists.",
                           {"name": ["A warehouse with this name exists."]})
            w.name = name[:200]
        if data.get("state") not in (None, ""):
            w.state = str(data["state"]).strip()[:100]
        for key in ("active", "is_active"):
            if key in data and data[key] is not None:
                w.is_active = bool(data[key])
        w.save()
        return ok(warehouse_out(w))
    return err(405, "method_not_allowed", "This cannot be done here.")


def _received_packs(delivery):
    received = int(getattr(delivery, "received_quantity", 0) or 0)
    if received == 0 and delivery.status in (
            "accepted", "delivered", "verified", "completed",
            "closed_with_shortage"):
        received = int(delivery.quantity or 0)
    return received


def warehouse_account_rows(month=None, as_of=None):
    """Per warehouse + material account. Legacy typed-name deliveries
    group by normalised name; picker deliveries group by warehouse id.
    owe = received*price - paid - returned_accepted*price (snapshot
    values summed per delivery, equal to the formula at one price).
    sold_packs is the paid equivalent (paid / price)."""
    from .changes_20261230 import parse_month, warehouse_key, warehouse_price
    Delivery = _m("finished_store.WarehouseDelivery")
    Payment = _m("api_v1.WarehousePayment")
    Return = _m("api_v1.WarehouseReturn")
    Warehouse = _m("finished_store.Warehouse")
    bounds = parse_month(month) if month else None
    if as_of is not None and bounds is None:
        # Outstanding at a date: everything up to that date.
        bounds = (date.min, as_of)
    accounts = {}

    def acct(ref_id, name, state=""):
        if not ref_id:
            for existing in accounts.values():
                if existing["warehouse_key"] == warehouse_key(name):
                    if state and not existing["state"]:
                        existing["state"] = state
                    return existing
        key = ("id", ref_id) if ref_id else ("name", warehouse_key(name))
        if key not in accounts:
            accounts[key] = {
                "warehouse_id": ref_id, "warehouse_name": name,
                "name": name, "state": state or "",
                "warehouse_key": warehouse_key(name),
                "_mat": {m: {"received": 0, "sent": 0, "pending_delivery": 0,
                             "value": D0, "unpriced": 0, "paid": D0,
                             "returned_accepted": 0, "returned_pending": 0,
                             "returned_value": D0, "sold_recorded": D0,
                             "sold_unrecorded_paid": D0,
                             "has_sold_recorded": False,
                             "price": None,
                             "price_date": None}
                         for m in MATERIALS}}
        if state and not accounts[key]["state"]:
            accounts[key]["state"] = state
        return accounts[key]

    if Warehouse is not None:
        for w in Warehouse.objects.all():
            acct(w.pk, w.name, w.state)
    if Delivery is not None:
        for d in Delivery.objects.all().order_by("date", "id"):
            if bounds and not (bounds[0] <= d.date <= bounds[1]):
                # Month view still needs opening received/owe: count
                # pre-month deliveries in the account (carry-forward).
                if d.date > bounds[1]:
                    continue
            name = d.display_warehouse_name or "Warehouse"
            a = acct(d.warehouse_id, name, getattr(d, "state", ""))
            mat = d.material_type if d.material_type in MATERIALS else "maize"
            bm = a["_mat"][mat]
            received = _received_packs(d)
            bm["received"] += received
            bm["sent"] += int(d.quantity or 0)
            if d.status in ("pending", "partial"):
                bm["pending_delivery"] += max(0, int(d.quantity or 0) - received)
            price = getattr(d, "unit_price", None)
            if price is None:
                bm["unpriced"] += received
            else:
                size = dec(str(d.product_size).replace("kg", ""), Decimal("10"))
                per_pack = Decimal(price) * (size / Decimal("10"))
                bm["value"] += per_pack * received
                bm["price"] = per_pack
                bm["price_date"] = d.date
    if Payment is not None:
        for p in Payment.objects.all().order_by("date", "id"):
            if bounds and p.date > bounds[1]:
                continue
            a = acct(p.warehouse_ref_id, p.warehouse_name)
            mat = p.material if p.material in MATERIALS else None
            if mat:
                a["_mat"][mat]["paid"] += p.amount
                if p.sold_packs is not None:
                    a["_mat"][mat]["sold_recorded"] += Decimal(p.sold_packs)
                    a["_mat"][mat]["has_sold_recorded"] = True
                else:
                    # Money recorded with no packs figure (legacy
                    # warehouse-payments): packs sold are derived
                    # from the money below, once, never double-counted
                    # alongside recorded results.
                    a["_mat"][mat]["sold_unrecorded_paid"] += Decimal(
                        p.amount or 0)
            else:
                # Legacy payment with no material: allocate to the
                # material(s) with value owed, maize first, so the
                # warehouse total never double-counts.
                left = Decimal(p.amount)
                for m in MATERIALS:
                    owed_m = a["_mat"][m]["value"] - a["_mat"][m]["paid"]
                    take = min(left, max(owed_m, D0))
                    a["_mat"][m]["paid"] += take
                    a["_mat"][m]["sold_unrecorded_paid"] += take
                    left -= take
                if left > 0:
                    a["_mat"]["maize"]["paid"] += left
                    a["_mat"]["maize"]["sold_unrecorded_paid"] += left
    if Return is not None:
        for r in Return.objects.all().order_by("date", "id"):
            if bounds and r.date > bounds[1]:
                continue
            a = acct(r.warehouse_ref_id, r.warehouse_name)
            mat = r.material if r.material in MATERIALS else "maize"
            bm = a["_mat"][mat]
            bm["returned_accepted"] += int(r.accepted_packs or 0)
            if r.status in ("pending", "partial"):
                bm["returned_pending"] += max(
                    0, int(r.packs or 0) - int(r.accepted_packs or 0))
            price = r.unit_price if r.unit_price is not None else bm["price"]
            if price is not None:
                bm["returned_value"] += Decimal(price) * int(r.accepted_packs or 0)

    rows = []
    for a in accounts.values():
        by_material = {}
        totals = {"received": 0, "paid": D0, "owe": D0, "sold": D0,
                  "still_hold": D0, "unpaid_packs": D0,
                  "outstanding_packs": D0,
                  "returned_accepted": 0, "returned_pending": 0}
        for mat in MATERIALS:
            bm = a["_mat"][mat]
            price = bm["price"]
            if price is None:
                price = warehouse_price(mat)
            paid = bm["paid"]
            owe = bm["value"] - paid - bm["returned_value"]
            if owe < 0:
                owe = D0
            # MD warehouse price snapshot for money -> packs: the
            # weighted snapshot value of the packs given out (less
            # accepted returns) over those packs, so a later MD
            # price change never reprices goods already out and a
            # full payment always equals the unpaid packs. At one
            # price this is exactly that price. Unpriced packs keep
            # the latest priced snapshot / current MD price.
            _denom = bm["received"] - bm["returned_accepted"]
            _numer = bm["value"] - bm["returned_value"]
            if not bm["unpriced"] and _denom > 0 and _numer > 0:
                snapshot = _numer / Decimal(_denom)
            else:
                snapshot = price
            # Packs sold recorded on results (money-first results
            # store money / snapshot) plus money-only legacy
            # payments derived the same way. Counted once only.
            sold = bm["sold_recorded"] + (
                packs_from_money(bm["sold_unrecorded_paid"], snapshot)
                if snapshot and bm["sold_unrecorded_paid"] else D0)
            still = (Decimal(bm["received"]) - sold
                     - bm["returned_accepted"] - bm["returned_pending"])
            if still < 0:
                still = D0
            # Remaining unpaid packs are the packs still with the
            # warehouse; outstanding packs equivalent is the money
            # still owed at the snapshot price (it also covers
            # returned packs still Pending acceptance).
            unpaid_packs = still
            outstanding_packs = packs_from_money(owe, snapshot) \
                if snapshot else None
            by_material[mat] = {
                "material": mat,
                "received": bm["received"],
                "packs_received": bm["received"],
                "packs_sent": bm["sent"],
                "packs_pending": bm["pending_delivery"],
                "sold_packs": qty_str(sold),
                "packs_sold": qty_str(sold),
                "sold": qty_str(sold),
                "returned_accepted": bm["returned_accepted"],
                "returned_pending": bm["returned_pending"],
                "returned": bm["returned_accepted"],
                "still_hold": qty_str(still),
                "hold": qty_str(still),
                "held": qty_str(still),
                "packs_still_held": qty_str(still),
                "packs_with_warehouse": qty_str(still),
                "unpaid_packs": qty_str(unpaid_packs),
                "remaining_unpaid_packs": qty_str(unpaid_packs),
                "packs_remaining_unpaid": qty_str(unpaid_packs),
                "outstanding_packs_equivalent":
                    qty_str(outstanding_packs),
                "paid": money(paid), "amount_paid": money(paid),
                "paid_total": money(paid),
                "owe": money(owe), "outstanding": money(owe),
                "outstanding_amount": money(owe),
                "amount_owed": money(bm["value"]),
                "price": money(price),
                "price_per_10kg_pack": money(price),
                "snapshot_price": money(snapshot),
                "price_snapshot": money(snapshot),
                "conversion_price": money(snapshot),
                "snapshot_price_exact": qty_str(snapshot),
                "unpriced_packs": bm["unpriced"],
                "price_unknown": bm["unpriced"] > 0,
            }
            totals["received"] += bm["received"]
            totals["sold"] += sold
            totals["still_hold"] += still
            totals["unpaid_packs"] += unpaid_packs
            totals["outstanding_packs"] += outstanding_packs or D0
            totals["paid"] += paid
            totals["owe"] += owe
            totals["returned_accepted"] += bm["returned_accepted"]
            totals["returned_pending"] += bm["returned_pending"]
        row = {k: v for k, v in a.items() if not k.startswith("_")}
        row.update({
            "by_material": by_material,
            "received": totals["received"],
            "packs_received": totals["received"],
            "sold_packs": qty_str(totals["sold"]),
            "packs_sold": qty_str(totals["sold"]),
            "sold": qty_str(totals["sold"]),
            "still_hold": qty_str(totals["still_hold"]),
            "hold": qty_str(totals["still_hold"]),
            "held": qty_str(totals["still_hold"]),
            "packs_still_held": qty_str(totals["still_hold"]),
            "packs_with_warehouse": qty_str(totals["still_hold"]),
            "unpaid_packs": qty_str(totals["unpaid_packs"]),
            "remaining_unpaid_packs": qty_str(totals["unpaid_packs"]),
            "packs_remaining_unpaid": qty_str(totals["unpaid_packs"]),
            "outstanding_packs_equivalent":
                qty_str(totals["outstanding_packs"]),
            "returned": totals["returned_accepted"],
            "packs_returned": totals["returned_accepted"],
            "returned_accepted": totals["returned_accepted"],
            "returned_pending": totals["returned_pending"],
            "paid": money(totals["paid"]),
            "amount_paid": money(totals["paid"]),
            "paid_total": money(totals["paid"]),
            "owe": money(totals["owe"]),
            "outstanding": money(totals["owe"]),
            "outstanding_amount": money(totals["owe"]),
            "amount_owed": money(sum(
                (dec(by_material[m]["amount_owed"], D0) for m in MATERIALS), D0)),
            "fully_paid": totals["owe"] == 0,
            "price_unknown": any(by_material[m]["price_unknown"]
                                 for m in MATERIALS),
            "unpriced_packs": sum(by_material[m]["unpriced_packs"]
                                  for m in MATERIALS),
            "prices": {m: by_material[m]["price"] for m in MATERIALS},
        })
        # Keep an account row only when the warehouse exists or has
        # activity; picker warehouses with no goods still list (MD/GM
        # select them to record a result against zero owed -> refused
        # with a clear message, and the picker shows the account).
        rows.append(row)
    rows.sort(key=lambda r: (-(dec(r["owe"], D0)), r["warehouse_name"].lower()))
    return rows


def _account_for(ref_id=None, name=None, material=None):
    from .changes_20261230 import warehouse_key
    for row in warehouse_account_rows():
        if ref_id and row["warehouse_id"] == ref_id:
            return row
        if not ref_id and name and row["warehouse_key"] == warehouse_key(name) \
                and not row["warehouse_id"]:
            return row
    if name:  # typed name matching a picker warehouse
        for row in warehouse_account_rows():
            if row["warehouse_key"] == warehouse_key(name):
                return row
    return None


def warehouse_accounts(request, ep, user, role, params, data):
    month = request.GET.get("month")
    rows = warehouse_account_rows(month=month)
    total_owe = sum((dec(r["owe"], D0) for r in rows), D0)
    from .changes_20261230 import warehouse_prices
    return ok({"warehouses": rows, "accounts": rows, "month": month,
               "total_outstanding": money(total_owe),
               "total_owe": money(total_owe),
               "prices": warehouse_prices()}, count=len(rows))


def warehouse_results(request, ep, user, role, params, data):
    """MD/GM record a warehouse result, money-first (2026-12-30f):
    money paid + material + returned packs (optional, Pending to
    Finished Goods) + Full/Partial + method. Packs sold are derived
    as money / MD warehouse price snapshot (exact Decimal, part
    packs allowed); money is capped at what is owed for the
    material and returned packs at what is held after those packs.
    The old packs_sold payload is still accepted (see below)."""
    if ep["method"] == "GET":
        Payment = _m("api_v1.WarehousePayment")
        qs = Payment.objects.all()
        if request.GET.get("warehouse_id", "").isdigit():
            qs = qs.filter(warehouse_ref_id=int(request.GET["warehouse_id"]))
        if request.GET.get("material"):
            qs = qs.filter(material=request.GET["material"].lower())
        if request.GET.get("month"):
            from .changes_20261230 import parse_month as _pm
            _b = _pm(request.GET["month"])
            if _b:
                qs = qs.filter(date__gte=_b[0], date__lte=_b[1])
        rows = [_result_out(p) for p in qs[:500]]
        return ok(rows, count=len(rows))
    if role not in ("md", "gm"):
        return err(403, "forbidden_role",
                   "Only the Managing Director or General Manager "
                   "records a warehouse result.")
    Warehouse = _m("finished_store.Warehouse")
    ref_raw = data.get("warehouse_id") or data.get("warehouse")
    name = str(data.get("warehouse_name") or "").strip()
    wh = None
    if str(ref_raw or "").isdigit():
        wh = Warehouse.objects.filter(pk=int(ref_raw)).first()
        if wh is None:
            return err(422, "validation_failed", "Select the warehouse.",
                       {"warehouse_id": ["That warehouse was not found."]})
        name = wh.name
    elif isinstance(ref_raw, str) and ref_raw.strip():
        name = name or ref_raw.strip()
    if not name:
        return err(422, "validation_failed", "Select the warehouse.",
                   {"warehouse_id": ["Select the warehouse."]})
    material = str(data.get("material") or data.get("material_type")
                   or "").strip().lower()
    fields = {}
    if material not in MATERIALS:
        fields["material"] = ["Choose maize or wheat."]
    returned = _int_field(
        data, ("returned_packs", "packs_returned", "returned", "returns"),
        "returned_packs", fields, default=0)
    # Old payload compatibility: packs_sold may still be sent. Money
    # is authoritative now (2026-12-30f); a claimed packs figure is
    # only a cap check, and only derives the money when no money was
    # sent with Full. Part money for claimed packs stores the exact
    # part packs the money covers, the rest stays unpaid/held.
    sold_in = None
    _sold_raw = next((data[k] for k in ("packs_sold", "sold_packs", "sold")
                      if data.get(k) not in (None, "")), None)
    if _sold_raw is not None:
        sold_in = dec(_sold_raw)
        if sold_in is None or sold_in < 0:
            fields["packs_sold"] = ["Enter packs sold of zero or more."]
            sold_in = None
    # Full/Partial is derived from the money against the amount
    # owed for the material (Sarah 2027-01-01): the client's
    # label -- "auto", blank, or even the wrong one -- never
    # blocks or mislabels the result.
    ptype = str(data.get("payment_type") or data.get("payment_status")
                or data.get("type") or "").strip().lower()
    ptype = {"part": "partial", "part_paid": "partial",
             "paid_in_full": "full", "complete": "full",
             "auto": "", "automatic": ""}.get(ptype, ptype)
    if ptype not in ("full", "partial", ""):
        ptype = ""
    method_pay = str(data.get("method") or data.get("payment_method")
                     or data.get("how_paid") or "").strip().lower()
    method_pay = {"bank_transfer": "transfer"}.get(method_pay, method_pay)
    if method_pay and method_pay not in ("cash", "transfer"):
        fields["method"] = ["Choose cash or transfer."]
    _amount_raw = next((data[k] for k in (
        "amount_paid", "money_paid", "paid_amount", "amount", "money")
        if data.get(k) not in (None, "")), None)
    amount = dec(_amount_raw) if _amount_raw is not None else None
    if _amount_raw is not None and (amount is None or amount < 0):
        fields["amount_paid"] = ["Enter the money paid, zero or more."]
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)
    amount = amount.quantize(CENT, rounding=ROUND_HALF_UP) \
        if amount is not None else None
    account = _account_for(wh.pk if wh else None, name)
    if account is None:
        return err(422, "validation_failed",
                   "That warehouse has no goods record.",
                   {"warehouse_id": ["No goods given to this warehouse."]})
    bm = account["by_material"][material]
    price = dec(bm.get("snapshot_price_exact")) or dec(bm["price"])
    owe = dec(bm["owe"], D0)
    still = dec(bm["still_hold"], D0)
    eps = Decimal("0.000000001")
    if Decimal(returned) > still + eps:
        return err(422, "validation_failed",
                   "Returned packs cannot be more than the warehouse "
                   "still holds.",
                   {"returned_packs": [
                       f"They still hold {qty_str(still)} {material} packs."]})
    if sold_in is not None and sold_in + Decimal(returned) > still + eps:
        return err(422, "validation_failed",
                   "Packs sold plus packs returned cannot be more "
                   "than the warehouse still holds.",
                   {"packs_sold": [
                       f"They still hold {qty_str(still)} {material} packs."]})
    # Money due for this material after the returned packs come
    # back at the snapshot price. Money is capped at this owed
    # figure for the material; the other material is untouched.
    due = owe - (Decimal(returned) * price if price else D0)
    if due < 0:
        due = D0
    due = due.quantize(CENT, rounding=ROUND_HALF_UP)
    if amount is None:
        if sold_in is not None and ptype in ("full", ""):
            if not price:
                return err(422, "validation_failed",
                           "The MD has not set the warehouse price for "
                           f"{material} yet.",
                           {"packs_sold": ["Warehouse price is not set."]})
            amount = (sold_in * price).quantize(
                CENT, rounding=ROUND_HALF_UP)
        elif ptype == "full":
            amount = due
        elif returned and due == 0:
            amount = D0
        else:
            return err(422, "validation_failed",
                       "Enter the money paid.",
                       {"amount_paid": ["Enter an amount above zero."]})
    if amount > 0 and not price:
        return err(422, "validation_failed",
                   "The MD has not set the warehouse price for "
                   f"{material} yet.",
                   {"amount_paid": ["Warehouse price is not set."]})
    sold_derived = packs_from_money(amount, price) if price else D0
    # Returned packs are capped by what is held after the packs the
    # money covers: sold-from-money + returned <= packs held.
    if returned and Decimal(returned) > still - sold_derived + eps:
        return err(422, "validation_failed",
                   "Returned packs cannot be more than the packs "
                   "left with the warehouse after the packs this "
                   "money covers.",
                   {"returned_packs": [
                       f"They hold {qty_str(still)} {material} packs and "
                       f"this money covers {qty_str(sold_derived)} packs."]})
    if amount > due:
        return err(422, "validation_failed",
                   "Never accept more than is owed for this material.",
                   {"amount_paid": [
                       f"Amount owed for {material} is {money(due)}."]})
    # Derived, always consistent: Full = money equals the whole
    # amount owed for the material (after returns); Partial =
    # less, and the shortfall stays outstanding with its packs
    # still at the warehouse. A claimed-packs figure does not
    # make a part payment "full" while money is still owed.
    if amount <= 0 and not returned:
        return err(422, "validation_failed",
                   "Enter the money paid.",
                   {"amount_paid": ["Enter an amount above zero."]})
    ptype = "full" if amount == due else "partial"
    if amount == 0 and returned == 0:
        return err(422, "nothing_owed",
                   "Record returned packs or money paid.",
                   {"amount_paid": ["Nothing was recorded."]})
    if not method_pay and amount > 0:
        return err(422, "validation_failed", "Choose cash or transfer.",
                   {"method": ["Choose cash or transfer."]})
    # Legacy guard: recorded packs sold can never exceed the packs
    # physically held less returns (old explicit-packs results).
    _max_sold = still - Decimal(returned)
    if sold_derived > _max_sold:
        sold_derived = max(_max_sold, D0).quantize(
            PACK_Q, rounding=ROUND_HALF_UP)
    pay_date = data.get("date") or date.today()
    if isinstance(pay_date, str):
        try:
            pay_date = date.fromisoformat(pay_date[:10])
        except ValueError:
            return err(422, "validation_failed", "Choose a valid date.",
                       {"date": ["Use YYYY-MM-DD."]})
    Payment = _m("api_v1.WarehousePayment")
    Return = _m("api_v1.WarehouseReturn")
    act = getattr(request, "_act_as", None)
    with transaction.atomic():
        # Re-check inside the transaction so two results cannot
        # overpay the material or return packs no longer held.
        locked = _account_for(wh.pk if wh else None, name)
        lbm = locked["by_material"][material]
        owe_now = dec(lbm["owe"], D0)
        price_now = dec(lbm.get("snapshot_price_exact")) or price
        due_now = owe_now - (Decimal(returned) * price_now
                             if price_now else D0)
        if amount > max(due_now, D0).quantize(CENT, rounding=ROUND_HALF_UP):
            return err(422, "validation_failed",
                       "Never accept more than is owed for this material.",
                       {"amount_paid": [
                           f"Amount owed for {material} is "
                           f"{money(max(due_now, D0))}."]})
        if returned and Decimal(returned) > dec(lbm["still_hold"], D0) \
                - sold_derived + eps:
            return err(422, "validation_failed",
                       "Returned packs cannot be more than the packs "
                       "left with the warehouse.",
                       {"returned_packs": [
                           f"They still hold {lbm['still_hold']} "
                           f"{material} packs."]})
        obj = Payment.objects.create(
            warehouse_name=account["warehouse_name"],
            warehouse_key=account["warehouse_key"],
            warehouse_ref_id=account["warehouse_id"],
            material=material, returned_packs=returned,
            unit_price=price,
            sold_packs=sold_derived,
            amount=amount, payment_type=ptype, method=method_pay,
            date=pay_date, note=str(data.get("note") or ""),
            recorded_by_id=(act["actor_id"] if act else user.pk),
            recorded_by_name=(act["actor_name"] if act else _name(user)),
            recorded_by_role=(act["acted_role"] if act else role),
            acted_role=(act["acted_role"] if act else ""),
            on_behalf_of_id=(act["target_id"] if act else None),
            on_behalf_of_name=(act["staff_name"] if act else ""))
        ret = None
        if returned:
            ret = Return.objects.create(
                warehouse_ref_id=account["warehouse_id"],
                warehouse_name=account["warehouse_name"],
                warehouse_key=account["warehouse_key"],
                material=material, packs=returned, unit_price=price,
                result_id=obj.pk, recorded_by_id=user.pk,
                recorded_by_name=_name(user),
                note=str(data.get("note") or ""), date=pay_date)
    if ret is not None:
        _notify("returns_waiting", actor=user, sender=user,
                receiver=None, extra_roles=("finished_store",),
                reference=f"api:warehouse-returns:{ret.pk}",
                dedupe_suffix="pending",
                payload={"resource": "warehouse-returns",
                         "record_id": ret.pk, "material": material,
                         "packs": returned,
                         "warehouse_name": account["warehouse_name"],
                         "action": "accept_return",
                         "status": "pending",
                         "status_label": "Waiting for your decision"})
    out = _result_out(obj)
    out["account"] = _account_for(account["warehouse_id"],
                                  account["warehouse_name"])
    _abm = (out["account"] or {}).get("by_material", {}).get(material, {})
    out["remaining_unpaid_packs"] = _abm.get("remaining_unpaid_packs")
    out["unpaid_packs"] = _abm.get("unpaid_packs")
    out["outstanding"] = _abm.get("outstanding")
    out["outstanding_amount"] = _abm.get("outstanding")
    out["paid_total"] = _abm.get("paid_total")
    out["warehouse_return"] = _return_out(ret) if ret else None
    out["return_status"] = "pending" if ret else None
    return ok(out, 201)

def _result_out(p):
    return {"id": p.pk, "warehouse_id": p.warehouse_ref_id,
            "warehouse_name": p.warehouse_name, "material": p.material,
            "returned_packs": p.returned_packs,
            "amount_paid": money(p.amount), "amount": money(p.amount),
            "payment_type": p.payment_type,
            "payment_type_label": (p.payment_type or "").title(),
            "payment_status": p.payment_type,
            "method": p.method,
            "unit_price": money(p.unit_price),
            "snapshot_price": money(p.unit_price),
            "price_snapshot": money(p.unit_price),
            "sold_packs": qty_str(p.sold_packs),
            "packs_sold": qty_str(p.sold_packs),
            "packs_sold_derived": qty_str(p.sold_packs),
            "payment_method": p.method,
            "date": p.date.isoformat() if p.date else None,
            "note": p.note, "recorded_by_id": p.recorded_by_id,
            "recorded_by_name": p.recorded_by_name,
            "created_at": p.created_at.isoformat() if p.created_at else None}


def _return_out(r):
    if r is None:
        return None
    remaining = max(0, r.packs - r.accepted_packs) \
        if r.status in ("pending", "partial") else 0
    return {"id": r.pk, "warehouse_id": r.warehouse_ref_id,
            "warehouse_name": r.warehouse_name, "material": r.material,
            "packs": r.packs, "returned_packs": r.packs,
            "accepted_packs": r.accepted_packs,
            "pending_packs": remaining, "status": r.status,
            "status_label": {"pending": "Waiting for your decision",
                             "partial": "Part accepted",
                             "accepted": "Accepted",
                             "rejected": "Rejected"}.get(r.status, r.status),
            "unit_price": money(r.unit_price),
            "result_id": r.result_id,
            "recorded_by_name": r.recorded_by_name,
            "decided_by_name": r.decided_by_name,
            "rejection_reason": r.rejection_reason,
            "date": r.date.isoformat() if r.date else None,
            "created_at": r.created_at.isoformat() if r.created_at else None}


def warehouse_returns(request, ep, user, role, params, data):
    Return = _m("api_v1.WarehouseReturn")
    path = ep["path"]
    if ep["method"] == "GET" and not params.get("id"):
        qs = Return.objects.all()
        if request.GET.get("status"):
            _st = request.GET["status"].strip().lower().replace(" ", "_")
            _st = {"waiting": "pending",
                   "waiting_for_your_decision": "pending",
                   "part_accepted": "partial"}.get(_st, _st)
            if _st not in ("all", "any"):
                qs = qs.filter(status=_st)
        rows = [_return_out(r) for r in qs[:500]]
        return ok(rows, count=len(rows))
    ret = Return.objects.filter(pk=params["id"]).first() \
        if str(params.get("id") or "").isdigit() else None
    if ret is None:
        return err(404, "not_found", "Warehouse return not found.")
    if ep["method"] == "GET":
        return ok(_return_out(ret))
    if role != "finished_store":
        return err(403, "forbidden_role",
                   "Only the Finished Goods Store Officer decides a "
                   "warehouse return.")
    if ret.status not in ("pending", "partial"):
        return err(409, "invalid_transition",
                   "This return was already decided.")
    remaining = ret.packs - ret.accepted_packs
    if path.endswith("/reject/"):
        reason = str(data.get("reason") or data.get("note") or "").strip()
        if not reason:
            return err(422, "validation_failed",
                       "Write the reason for rejecting.",
                       {"reason": ["Write the reason."]})
        ret.status = "rejected" if ret.accepted_packs == 0 else "partial"
        if ret.accepted_packs:
            # Accepted part stays accepted; the rest is rejected and
            # goes back to the warehouse account.
            ret.status = "accepted"
        ret.rejection_reason = reason[:500]
        ret.decided_by_id = user.pk
        ret.decided_by_name = _name(user)
        ret.decided_at = timezone.now()
        ret.save()
        _notify("handover_returned", actor=user, sender=user,
                receiver=None, extra_users=(ret.recorded_by_id,),
                reference=f"api:warehouse-returns:{ret.pk}",
                dedupe_suffix=f"rejected:{ret.decided_at.isoformat()}",
                payload={"resource": "warehouse-returns",
                         "record_id": ret.pk, "material": ret.material,
                         "packs": remaining, "reason": reason})
        return ok(_return_out(ret))
    # accept (all or part)
    fields = {}
    accept = _int_field(
        data, ("accepted_packs", "packs", "quantity", "qty"),
        "accepted_packs", fields, default=remaining, minimum=1)
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)
    if accept > remaining:
        return err(422, "validation_failed",
                   "Accepted packs cannot be more than the packs "
                   "waiting.",
                   {"accepted_packs": [f"Only {remaining} packs are waiting."]})
    Stock = _m("bag_stock.FinishedStoreStock")
    with transaction.atomic():
        ret = Return.objects.select_for_update().get(pk=ret.pk)
        if ret.status not in ("pending", "partial"):
            return err(409, "invalid_transition",
                       "This return was already decided.")
        remaining = ret.packs - ret.accepted_packs
        if accept > remaining:
            return err(422, "validation_failed",
                       "Accepted packs cannot be more than the packs waiting.",
                       {"accepted_packs": [f"Only {remaining} packs are waiting."]})
        ret.accepted_packs += accept
        ret.status = "accepted" if ret.accepted_packs >= ret.packs else "partial"
        ret.decided_by_id = user.pk
        ret.decided_by_name = _name(user)
        ret.decided_at = timezone.now()
        ret.save()
        row, _created = Stock.objects.select_for_update().get_or_create(
            material=ret.material, pack_size_kg=Decimal("10"),
            defaults={"packs": 0})
        row.packs += accept
        row.save(update_fields=["packs"])
    _notify("handover_accepted" if ret.status == "accepted"
            else "handover_partial",
            actor=user, sender=user, receiver=None,
            extra_users=(ret.recorded_by_id,),
            reference=f"api:warehouse-returns:{ret.pk}",
            dedupe_suffix=f"{ret.status}:{ret.accepted_packs}",
            payload={"resource": "warehouse-returns",
                     "record_id": ret.pk, "material": ret.material,
                     "packs": accept, "status": ret.status})
    out = _return_out(ret)
    out["account"] = _account_for(ret.warehouse_ref_id, ret.warehouse_name)
    return ok(out)


# ---------------------------------------------------------------- labour
def current_labour_rate(on=None):
    """(labour_per_bag, cleaner_per_bag) in force, each independent
    (Sarah 2027-01-01): the latest non-null value per rate wins, so
    setting labour alone never requires or resets cleaner, and
    vice versa. Legacy Labour/Cleaning configs are the per-rate
    fallback so old MD settings keep working. Cleaner is ONE rate:
    if legacy rows differ per material, the latest single value is
    used, never two rates."""
    Rate = _m("api_v1.LabourRate")
    when = on or timezone.now()
    if isinstance(when, date) and not isinstance(when, datetime):
        when = timezone.make_aware(datetime.combine(when, time.max))

    def latest(field):
        if Rate is None:
            return None
        row = (Rate.objects.filter(
            effective_at__lte=when, **{f"{field}__isnull": False})
            .first())
        return getattr(row, field) if row is not None else None

    labour = latest("labour_per_bag")
    cleaner = latest("cleaner_per_bag")
    if labour is not None and cleaner is not None:
        return labour, cleaner
    Labour = _m("pricing.LabourCostConfig")
    Cleaning = _m("pricing.CleaningCostConfig")
    on_date = when.date()
    if labour is None and Labour is not None:
        cfg = Labour.get_active_config(on_date)
        labour = cfg.labour_cost_per_sack if cfg else None
    if cleaner is None and Cleaning is not None:
        cfg = Cleaning.objects.filter(
            effective_from__lte=on_date).order_by(
            "-effective_from", "-id").first()
        cleaner = cfg.cleaning_cost_per_bag if cfg else None
    return labour, cleaner


labour_rates_at = current_labour_rate


def current_bill_rate(on=None):
    """Bill (electricity) cost per raw bag in force, or None if the
    MD has not set it yet (2026-12-30d). Read from the same rate
    history rows as labour/cleaner so a later change never reprices
    an earlier sale date."""
    Rate = _m("api_v1.LabourRate")
    if Rate is None:
        return None
    when = on or timezone.now()
    if isinstance(when, date) and not isinstance(when, datetime):
        when = timezone.make_aware(datetime.combine(when, time.max))
    row = (Rate.objects.filter(effective_at__lte=when,
                               bill_per_bag__isnull=False).first())
    return row.bill_per_bag if row is not None else None


def labour_accrual():
    """Total accrued = milling bags x rate effective at milling
    (snapshot on the record when present, else rate history).
    Returns (total, bags, unpriced_bags, labour_total,
    cleaner_total): labour money and cleaner money stay separate
    figures; total is their sum for the payment cap."""
    Milling = _m("bag_stock.MillingRecord")
    Rate = _m("api_v1.LabourRate")
    total = D0
    labour_total = D0
    cleaner_total = D0
    bags_total = 0
    unpriced_bags = 0
    if Milling is None:
        return total, bags_total, unpriced_bags, labour_total, cleaner_total
    rates = list(Rate.objects.all().order_by("effective_at", "id")) \
        if Rate else []

    def rate_at(when):
        # Each rate independently: latest non-null value at/before
        # the milling time (rows carry only the rate changed).
        labour = cleaner = None
        for r in rates:
            if r.effective_at > when:
                break
            if r.labour_per_bag is not None:
                labour = r.labour_per_bag
            if r.cleaner_per_bag is not None:
                cleaner = r.cleaner_per_bag
        if labour is None or cleaner is None:
            hist_labour, hist_cleaner = current_labour_rate(when)
            labour = labour if labour is not None else hist_labour
            cleaner = cleaner if cleaner is not None else hist_cleaner
        return labour, cleaner

    for rec in Milling.objects.all().iterator():
        bags = int(rec.bags or 0)
        bags_total += bags
        labour = getattr(rec, "labour_per_bag_snapshot", None)
        cleaner = getattr(rec, "cleaner_per_bag_snapshot", None)
        if labour is None or cleaner is None:
            when = rec.created_at or timezone.make_aware(
                datetime.combine(rec.date, time.min))
            hist_labour, hist_cleaner = rate_at(when)
            labour = labour if labour is not None else hist_labour
            cleaner = cleaner if cleaner is not None else hist_cleaner
        if labour is None and cleaner is None:
            unpriced_bags += bags
            continue
        labour_total += bags * (labour or D0)
        cleaner_total += bags * (cleaner or D0)
        total += bags * ((labour or D0) + (cleaner or D0))
    return (total.quantize(CENT), bags_total, unpriced_bags,
            labour_total.quantize(CENT),
            cleaner_total.quantize(CENT))


def labour_payload():
    labour, cleaner = current_labour_rate()
    total, bags, unpriced, labour_total, cleaner_total = \
        labour_accrual()
    Payment = _m("api_v1.LabourPayment")
    paid = Payment.objects.aggregate(t=Sum("amount"))["t"] or D0 \
        if Payment else D0
    remaining = total - paid
    if remaining < 0:
        remaining = D0
    payments = [{
        "id": p.pk, "amount": money(p.amount), "method": p.method,
        "note": p.note, "date": p.date.isoformat() if p.date else None,
        "recorded_by_name": p.recorded_by_name,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    } for p in Payment.objects.all()[:200]] if Payment else []
    bill = current_bill_rate()
    return {
        "labour_per_bag": money(labour),
        "cleaner_per_bag": money(cleaner),
        "bill_per_bag": money(bill),
        "bill_cost_per_bag": money(bill),
        "electricity_cost_per_bag": money(bill),
        "rates_set": labour is not None and cleaner is not None,
        "labour_set": labour is not None,
        "cleaner_set": cleaner is not None,
        "bill_set": bill is not None,
        "bags_milled": bags, "unpriced_bags": unpriced,
        # Total labour money and the rates remain (2026-12-31);
        # labour and cleaner totals are separate figures. The
        # payment-recording endpoint stays on the server.
        "total_labour_money": money(labour_total),
        "labour_total": money(labour_total),
        "total_cleaner_money": money(cleaner_total),
        "cleaner_total": money(cleaner_total),
        "total_accrued": money(total), "total": money(total),
        "paid": money(paid), "remaining": money(remaining),
        "payments": payments,
        "basis": ("Labour money = bags milled x labour rate at "
                  "milling; cleaner money likewise at the cleaner "
                  "rate. Financial Performance deducts labour on "
                  "the sold basis (packs sold / 8.3 bags x rate), "
                  "never on unsold packs."),
    }


def labour(request, ep, user, role, params, data):
    if role != "md":
        return err(403, "forbidden_role",
                   "The Labour page is for the Managing Director only.")
    path = ep["path"]
    if ep["method"] == "GET":
        return ok(labour_payload())
    if path.endswith("/rates/") or path.rstrip("/").endswith("/labour"):
        # Each rate set/edited independently (Sarah 2027-01-01):
        # send labour alone, cleaner alone, or bill alone; the
        # others keep their current value (or stay not set).
        fields = {}
        labour_v = dec(data.get("labour_per_bag",
                                data.get("labour_cost_per_bag")))
        cleaner_v = dec(data.get("cleaner_per_bag",
                                 data.get("cleaner_cost_per_bag",
                                          data.get("cleaning_cost_per_bag"))))
        bill_v = dec(data.get("bill_per_bag",
                              data.get("bill_cost_per_bag",
                                       data.get("electricity_cost_per_bag",
                                                data.get("electricity_per_bag")))))
        if labour_v is None and cleaner_v is None and bill_v is None:
            fields["labour_per_bag"] = [
                "Enter the labour, cleaner or bill cost per bag."]
        if labour_v is not None and labour_v < 0:
            fields["labour_per_bag"] = ["Enter zero or more."]
        if cleaner_v is not None and cleaner_v < 0:
            fields["cleaner_per_bag"] = ["Enter zero or more."]
        if bill_v is not None and bill_v < 0:
            fields["bill_per_bag"] = ["Enter zero or more."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        Rate = _m("api_v1.LabourRate")
        Rate.objects.create(
            labour_per_bag=labour_v, cleaner_per_bag=cleaner_v,
            bill_per_bag=bill_v,
            effective_at=timezone.now(), created_by_id=user.pk,
            created_by_name=_name(user))
        # Keep legacy configs in step for older readers, only for
        # the rate actually changed (single cleaner rate written
        # for both materials).
        try:
            if labour_v is not None:
                _m("pricing.LabourCostConfig").objects.create(
                    labour_cost_per_sack=labour_v,
                    effective_from=date.today(), created_by=user)
            if cleaner_v is not None:
                Cleaning = _m("pricing.CleaningCostConfig")
                for mat in MATERIALS:
                    Cleaning.objects.create(
                        material_type=mat,
                        cleaning_cost_per_bag=cleaner_v,
                        effective_from=date.today(), created_by=user)
        except Exception:
            pass
        return ok(labour_payload(), 201)
    if path.endswith("/payments/"):
        amount = dec(data.get("amount"))
        method_pay = str(data.get("method") or "").strip().lower()
        fields = {}
        if amount is None or amount <= 0:
            fields["amount"] = ["Enter an amount above zero."]
        if method_pay and method_pay not in ("cash", "transfer"):
            fields["method"] = ["Choose cash or transfer."]
        if fields:
            return err(422, "validation_failed", "Check the fields.", fields)
        payload = labour_payload()
        remaining = dec(payload["remaining"], D0)
        if amount > remaining:
            return err(422, "validation_failed",
                       "Never pay more than the labour money remaining.",
                       {"amount": [f"Remaining is {money(remaining)}."]})
        Payment = _m("api_v1.LabourPayment")
        pay_date = data.get("date") or date.today()
        if isinstance(pay_date, str):
            try:
                pay_date = date.fromisoformat(pay_date[:10])
            except ValueError:
                pay_date = date.today()
        obj = Payment.objects.create(
            amount=amount, method=method_pay,
            note=str(data.get("note") or ""), date=pay_date,
            recorded_by_id=user.pk, recorded_by_name=_name(user))
        out = labour_payload()
        out["payment"] = {"id": obj.pk, "amount": money(obj.amount),
                          "method": obj.method, "note": obj.note}
        return ok(out, 201)
    return err(405, "method_not_allowed", "This cannot be done here.")


# ------------------------------------------------------------ commission
def commission_pct_for(sales_manager_id, material=None, on=None):
    """One % per Sales Manager. Falls back to the legacy per-material
    config only when the MD never set a per-manager rate."""
    Rate = _m("api_v1.CommissionRate")
    when = on or timezone.now()
    if isinstance(when, date) and not isinstance(when, datetime):
        when = timezone.make_aware(datetime.combine(when, time.max))
    if Rate is not None and sales_manager_id:
        row = Rate.objects.filter(
            sales_manager_id=sales_manager_id,
            effective_at__lte=when).first()
        if row is not None:
            return Decimal(row.percent)
    from pricing.retained import active_pct
    on_date = when.date() if isinstance(when, datetime) else when
    return active_pct(material or "maize", "10kg", on_date)


def commission(request, ep, user, role, params, data):
    Rate = _m("api_v1.CommissionRate")
    User = apps.get_model("accounts.User")
    if ep["method"] == "GET":
        rows = []
        seen = set()
        for r in Rate.objects.all():
            if r.sales_manager_id in seen:
                continue
            seen.add(r.sales_manager_id)
            sm = User.objects.filter(pk=r.sales_manager_id).first()
            rows.append({
                "sales_manager_id": r.sales_manager_id,
                "sales_manager_name": _name(sm) if sm else "",
                "percent": qty_str(r.percent),
                "commission_pct": qty_str(r.percent),
                "effective_at": r.effective_at.isoformat(),
            })
        # Current holder with no per-manager rate yet: show legacy %.
        from .role_management import current_holder
        holder, _c = current_holder("sales_manager")
        current = None
        if holder is not None:
            pct = commission_pct_for(holder.pk)
            current = {"sales_manager_id": holder.pk,
                       "sales_manager_name": _name(holder),
                       "percent": qty_str(pct),
                       "commission_pct": qty_str(pct)}
        return ok({"rates": rows, "current": current,
                   "shared_with_team": True}, count=len(rows))
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the Managing Director sets commission.")
    sm_id = data.get("sales_manager_id") or data.get("sales_manager")
    if not str(sm_id or "").isdigit():
        from .role_management import current_holder
        holder, _c = current_holder("sales_manager")
        sm_id = holder.pk if holder else None
    if not sm_id:
        return err(422, "validation_failed", "Choose the Sales Manager.",
                   {"sales_manager_id": ["Choose the Sales Manager."]})
    sm = User.objects.filter(pk=int(sm_id)).first()
    if sm is None:
        return err(422, "validation_failed", "Choose the Sales Manager.",
                   {"sales_manager_id": ["That staff member was not found."]})
    pct = dec(data.get("percent", data.get("commission_pct",
                                           data.get("pct"))))
    if pct is None or pct < 0 or pct > 100:
        return err(422, "validation_failed",
                   "Enter a percentage between 0 and 100.",
                   {"percent": ["Enter a percentage between 0 and 100."]})
    row = Rate.objects.create(
        sales_manager_id=sm.pk, percent=pct,
        effective_at=timezone.now(), created_by_id=user.pk)
    return ok({"id": row.pk, "sales_manager_id": sm.pk,
               "sales_manager_name": _name(sm),
               "percent": qty_str(pct), "commission_pct": qty_str(pct),
               "shared_with_team": True,
               "effective_at": row.effective_at.isoformat()}, 201)


# ---------------------------------------------------------- bran payments
def bran_payments(request, ep, user, role, params, data):
    Collection = _m("api_v1.BranCollection")
    Payment = _m("api_v1.BranPayment")
    coll = Collection.objects.filter(pk=params["id"]).first() \
        if str(params.get("id") or "").isdigit() else None
    if coll is None:
        return err(404, "not_found", "Bran collection not found.")
    if ep["method"] == "GET":
        rows = [{"id": p.pk, "amount": money(p.amount),
                 "method": p.method, "payment_type": p.payment_type,
                 "note": p.note,
                 "date": p.date.isoformat() if p.date else None,
                 "recorded_by_name": p.recorded_by_name}
                for p in Payment.objects.filter(collection_id=coll.pk)]
        return ok(rows, count=len(rows))
    if role != "gm":
        return err(403, "forbidden_role",
                   "Only the General Manager records bran money.")
    if coll.status not in ("partial", "confirmed"):
        return err(409, "invalid_transition",
                   "Confirm the collection before recording more money.")
    total = dec(coll.total_amount)
    if total is None:
        # No total recorded: the GM must enter it now (total or
        # price per bag) so follow-up money is capped, never
        # accepted against an unknown total.
        entered_total = dec(data.get(
            "total_amount", data.get("expected_total",
                                     data.get("total"))))
        entered_unit = dec(data.get(
            "unit_price", data.get("price_per_bag")))
        if entered_total is None and entered_unit is not None \
                and coll.bags:
            entered_total = entered_unit * coll.bags
        if entered_total is None or entered_total <= 0:
            return err(422, "validation_failed",
                       "Enter the total for this bran sale first.",
                       {"total_amount": [
                           "Total not recorded. Enter the total "
                           "or price per bag."]})
        total = entered_total
    paid_so_far = dec(coll.amount_paid, D0) or D0
    if total < paid_so_far:
        return err(422, "validation_failed",
                   "Total is less than money already paid.",
                   {"total_amount": ["Less than already paid."]})
    owing = total - paid_so_far
    ptype = str(data.get("payment_type") or data.get("type")
                or "").strip().lower()
    if ptype in ("part", "part_paid"):
        ptype = "partial"
    amount = dec(data.get("amount_paid", data.get("amount")))
    method_pay = str(data.get("method") or data.get("payment_method")
                     or "").strip().lower()
    fields = {}
    if ptype and ptype not in ("full", "partial"):
        fields["payment_type"] = ["Choose Full or Partial."]
    if method_pay and method_pay not in ("cash", "transfer"):
        fields["method"] = ["Choose cash or transfer."]
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)
    if owing is not None and owing <= 0:
        return err(422, "nothing_owed", "This bran sale is fully paid.",
                   {"amount": ["Nothing is owed."]})
    if ptype == "full":
        if owing is None:
            return err(422, "validation_failed",
                       "The total for this bran sale is not recorded.",
                       {"payment_type": ["Total not recorded."]})
        if amount is not None and amount.quantize(CENT) != owing.quantize(CENT):
            return err(422, "validation_failed", "This is partial, not full.",
                       {"payment_type": ["This is partial, not full."]})
        amount = owing
    else:
        if amount is None or amount <= 0:
            return err(422, "validation_failed", "Enter the amount paid.",
                       {"amount": ["Enter an amount above zero."]})
        if owing is not None and amount > owing:
            return err(422, "validation_failed",
                       "Never accept more than is owed.",
                       {"amount": [f"Amount owed is {money(owing)}."]})
        if owing is not None and amount == owing:
            if ptype == "partial":
                return err(422, "validation_failed",
                           "This is full, not partial.",
                           {"payment_type": ["This is full, not partial."]})
            ptype = "full"
        elif not ptype:
            ptype = "partial"
    pay_date = data.get("date") or date.today()
    if isinstance(pay_date, str):
        try:
            pay_date = date.fromisoformat(pay_date[:10])
        except ValueError:
            pay_date = date.today()
    with transaction.atomic():
        coll = Collection.objects.select_for_update().get(pk=coll.pk)
        paid_so_far = dec(coll.amount_paid, D0) or D0
        if coll.total_amount is None:
            coll.total_amount = total
            if coll.bags:
                coll.unit_price = (total / coll.bags).quantize(CENT)
        else:
            total = dec(coll.total_amount)
        if paid_so_far + amount > total:
            return err(422, "validation_failed",
                       "Never accept more than is owed.",
                       {"amount": [f"Amount owed is {money(total - paid_so_far)}."]})
        obj = Payment.objects.create(
            collection_id=coll.pk, amount=amount, method=method_pay,
            payment_type=ptype, note=str(data.get("note") or ""),
            date=pay_date, recorded_by_id=user.pk,
            recorded_by_name=_name(user))
        coll.amount_paid = paid_so_far + amount
        if total is not None and coll.amount_paid >= total:
            coll.payment_status = "full"
            if coll.status == "partial":
                coll.status = "confirmed"
        else:
            coll.payment_status = "partial"
        if method_pay:
            coll.payment_method = method_pay
        coll.save(update_fields=["amount_paid", "payment_status",
                                 "payment_method", "status",
                                 "total_amount", "unit_price",
                                 "updated_at"])
        # Keep the bran sale money in step (bran revenue = received).
        if coll.bran_sale_id:
            BrandSale = _m("production.BrandSale")
            sale = BrandSale.objects.filter(pk=coll.bran_sale_id).first()
            if sale is not None:
                if method_pay == "transfer":
                    sale.amount_transfer = (sale.amount_transfer or D0) + amount
                else:
                    sale.amount_cash = (sale.amount_cash or D0) + amount
                sale.save(update_fields=["amount_cash", "amount_transfer"])
    from .custody import _bran_out
    out = _bran_out(coll, user, role)
    out["payment"] = {"id": obj.pk, "amount": money(obj.amount),
                      "method": obj.method, "payment_type": ptype}
    out["amount_owing"] = money(
        (total - coll.amount_paid) if total is not None else None)
    return ok(out, 201)


# --------------------------------------------------------- records history
def _history_rows(month, search=""):
    from .changes_20261230 import parse_month
    bounds = parse_month(month)
    if not bounds:
        return None
    start, end, _key = bounds
    from .aggregates import _report_records
    User = apps.get_model("accounts.User")
    md = User.objects.filter(role="md").first()
    records = _report_records(start, end, md, "md")
    rows = []
    for r in records:
        actor = r.get("actor") or {}
        fields = r.get("fields") or {}
        whom = ""
        for f in ("warehouse_name", "customer_name", "buyer_name", "buyer",
                  "supplier", "cleaner", "supply_to", "description"):
            if fields.get(f):
                whom = str(fields[f])
                break
        qty = ""
        for f in ("packs", "qty_sold", "quantity", "bags", "num_bags",
                  "qty_issued", "qty_received", "clean_bags"):
            if fields.get(f) not in (None, ""):
                qty = str(fields[f])
                break
        amount = ""
        for f in ("amount", "total", "total_sale_value", "gross_value",
                  "amount_paid", "amount_returned", "total_amount"):
            if fields.get(f) not in (None, ""):
                amount = str(fields[f])
                break
        row = {
            "date": r.get("date"), "reference": r.get("reference"),
            "receipt": r.get("reference"),
            "action": r.get("title") or r.get("type_label") or "",
            "to": whom, "qty": qty,
            "record": r.get("type_label"), "resource": r.get("resource"),
            "record_id": r.get("record_id"),
            "who": actor.get("full_name") or r.get("actor_name") or "",
            "who_role": actor.get("role_label") or actor.get("role") or "",
            "what": r.get("title") or r.get("type_label") or "",
            "whom": whom, "material": r.get("material") or "",
            "quantity": qty, "amount": amount,
            "status": r.get("status_label") or r.get("status") or "",
        }
        rows.append(row)
    # Warehouse results / labour / bran payments are not in the
    # generic sections; add them so the month is complete.
    Payment = _m("api_v1.WarehousePayment")
    if Payment is not None:
        for p in Payment.objects.filter(date__gte=start, date__lte=end):
            rows.append({
                "date": p.date.isoformat(), "reference": f"WHR-{p.pk}",
                "record": "Warehouse result", "resource": "warehouse-results",
                "record_id": p.pk, "who": p.recorded_by_name,
                "who_role": p.recorded_by_role,
                "what": f"Warehouse result ({p.material}) "
                        f"returned {p.returned_packs} packs",
                "whom": p.warehouse_name, "material": p.material,
                "quantity": str(p.returned_packs),
                "amount": money(p.amount), "status": p.payment_type.title()})
    LabourPay = _m("api_v1.LabourPayment")
    if LabourPay is not None:
        for p in LabourPay.objects.filter(date__gte=start, date__lte=end):
            rows.append({
                "date": p.date.isoformat(), "reference": f"LAB-{p.pk}",
                "record": "Labour payment", "resource": "labour",
                "record_id": p.pk, "who": p.recorded_by_name,
                "who_role": "md", "what": "Labour payment",
                "whom": "Labourers", "material": "", "quantity": "",
                "amount": money(p.amount), "status": "Paid"})
    rows.sort(key=lambda r: (r["date"] or "", r["record_id"] or 0),
              reverse=True)
    if search:
        needle = search.lower()
        rows = [r for r in rows if needle in " ".join(
            str(v) for v in r.values()).lower()]
    return rows


def records_history(request, ep, user, role, params, data):
    if role != "md":
        return err(403, "forbidden_role",
                   "Records History is for the Managing Director only.")
    from .changes_20261230 import (current_month, ensure_month_rollover,
                                    parse_month)
    ensure_month_rollover()
    month = request.GET.get("month") or current_month()
    if not parse_month(month):
        return err(422, "validation_failed", "Choose a valid month.",
                   {"month": ["Use YYYY-MM."]})
    search = request.GET.get("search") or request.GET.get("q") or ""
    fmt = str(request.GET.get("format") or "").lower()
    rows = _history_rows(month, search)
    if fmt == "csv":
        # Tabular CSV (2026-12-30d): header row first, then one row
        # per record. Columns: date/receipt/who/action/to/material/
        # qty/amount/status.
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Date", "Receipt", "Who", "Action", "To",
                         "Material", "Qty", "Amount (NGN)", "Status"])
        for r in rows:
            writer.writerow([r["date"], r["reference"], r["who"],
                             r["what"], r["whom"], r["material"],
                             r["quantity"], r["amount"], r["status"]])
        resp = HttpResponse("\ufeff" + buf.getvalue(),
                            content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = \
            f'attachment; filename="noor-records-{month}.csv"'
        return resp
    if fmt == "pdf":
        pdf = _branded_pdf_table(rows, month)
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = \
            f'attachment; filename="noor-records-{month}.pdf"'
        return resp
    try:
        page = max(1, int(request.GET.get("page") or 1))
    except ValueError:
        page = 1
    try:
        per_page = min(100, max(1, int(request.GET.get("per_page")
                                       or request.GET.get("limit") or 20)))
    except ValueError:
        per_page = 20
    total = len(rows)
    start = (page - 1) * per_page
    page_rows = rows[start:start + per_page]
    return ok({"month": month, "records": page_rows, "rows": page_rows,
               "total": total, "page": page, "per_page": per_page,
               "pages": (total + per_page - 1) // per_page if total else 0},
              count=total)


# ------------------------------------------------------- reverse requests
def reverse_requests(request, ep, user, role, params, data):
    Req = _m("api_v1.ReverseAcceptanceRequest")
    if ep["method"] == "GET" and not params.get("id"):
        qs = Req.objects.all()
        if role != "md":
            qs = qs.filter(requested_by_id=user.pk)
        if request.GET.get("status"):
            qs = qs.filter(status=request.GET["status"])
        rows = [_reverse_out(r) for r in qs[:200]]
        return ok(rows, count=len(rows))
    req = Req.objects.filter(pk=params["id"]).first() \
        if str(params.get("id") or "").isdigit() else None
    if req is None:
        return err(404, "not_found", "Request not found.")
    if ep["method"] == "GET":
        return ok(_reverse_out(req))
    # MD decision: approve performs the reversal now; reject leaves
    # the acceptance exactly as it was.
    if role != "md":
        return err(403, "forbidden_role",
                   "Only the Managing Director decides a reverse "
                   "acceptance request.")
    if req.status != "pending":
        return err(409, "invalid_transition",
                   "This request was already decided.")
    decision = str(data.get("decision") or data.get("action")
                   or "").strip().lower()
    if ep["path"].endswith("/approve/"):
        decision = "approve"
    elif ep["path"].endswith("/reject/"):
        decision = "reject"
    if decision not in ("approve", "approved", "reject", "rejected"):
        return err(422, "validation_failed", "Choose approve or reject.",
                   {"decision": ["Choose approve or reject."]})
    note = str(data.get("note") or data.get("reason") or "")[:500]
    if decision.startswith("reject"):
        req.status = "rejected"
        req.decided_by_id = user.pk
        req.decided_at = timezone.now()
        req.decision_note = note
        req.save()
        _notify("correction_decided", actor=user, sender=None,
                receiver=req.requested_by_id,
                reference=f"api:reverse-acceptance-requests:{req.pk}",
                dedupe_suffix="rejected",
                payload={"resource": "reverse-acceptance-requests",
                         "record_id": req.pk,
                         "original_resource": req.resource,
                         "original_record_id": req.record_id,
                         "status": "rejected"})
        return ok(_reverse_out(req))
    # Approve: run the real reversal as the original receiver.
    from .handover_ops import reverse_acceptance
    from . import enforcement as E
    User = apps.get_model("accounts.User")
    requester = User.objects.filter(pk=req.requested_by_id).first()
    if requester is None:
        return err(422, "validation_failed", "The requester was not found.")
    from .auth import role_of
    try:
        if req.resource == "bran-collections":
            from .custody import reverse_bran_collection
            reverse_bran_collection(req.record_id, req.reason, requester)
        else:
            reverse_acceptance(req.resource, req.record_id,
                               {"reason": req.reason}, requester,
                               role_of(requester), md_approved=True)
    except E.ApiError as e:
        return err(e.status, e.code, e.message, e.fields)
    req.status = "approved"
    req.decided_by_id = user.pk
    req.decided_at = timezone.now()
    req.decision_note = note
    req.save()
    _notify("correction_decided", actor=user, sender=None,
            receiver=req.requested_by_id,
            reference=f"api:reverse-acceptance-requests:{req.pk}",
            dedupe_suffix="approved",
            payload={"resource": "reverse-acceptance-requests",
                     "record_id": req.pk,
                     "original_resource": req.resource,
                     "original_record_id": req.record_id,
                     "status": "approved"})
    return ok(_reverse_out(req))


def _reverse_out(r):
    return {"id": r.pk, "resource": r.resource, "record_id": r.record_id,
            "requested_by_id": r.requested_by_id,
            "requested_by_name": r.requested_by_name,
            "reason": r.reason, "status": r.status,
            "status_label": {"pending": "Waiting for MD",
                             "approved": "Approved",
                             "rejected": "Rejected"}.get(r.status, r.status),
            "decided_by_id": r.decided_by_id,
            "decision_note": r.decision_note,
            "created_at": r.created_at.isoformat() if r.created_at else None}


def request_reverse(resource, record_id, reason, user):
    """Create (or return the open) reverse-acceptance request and
    alert the MD. Nothing moves until the MD approves."""
    Req = _m("api_v1.ReverseAcceptanceRequest")
    existing = Req.objects.filter(
        resource=resource, record_id=record_id, status="pending").first()
    if existing is not None:
        return existing, False
    req = Req.objects.create(
        resource=resource, record_id=record_id,
        requested_by_id=user.pk, requested_by_name=_name(user),
        reason=str(reason)[:2000])
    _notify("needs_review", actor=user, sender=user, receiver=None,
            extra_roles=("md",),
            reference=f"api:reverse-acceptance-requests:{req.pk}",
            dedupe_suffix="pending",
            title="Reverse acceptance waiting for MD",
            body="A receiver asked to reverse an acceptance. "
                 "Open the record to decide.",
            payload={"resource": "reverse-acceptance-requests",
                     "record_id": req.pk,
                     "original_resource": resource,
                     "original_record_id": record_id,
                     "status": "pending",
                     "status_label": "Waiting for MD"})
    return req, True


def handle_contract(request, ep, user, role, params, data):
    res = ep["resource"]
    if res == "warehouses":
        return warehouses(request, ep, user, role, params, data)
    if res == "warehouse-accounts":
        return warehouse_accounts(request, ep, user, role, params, data)
    if res == "warehouse-results":
        return warehouse_results(request, ep, user, role, params, data)
    if res == "warehouse-returns":
        return warehouse_returns(request, ep, user, role, params, data)
    if res == "labour":
        return labour(request, ep, user, role, params, data)
    if res == "commission":
        return commission(request, ep, user, role, params, data)
    if res == "bran-payments":
        return bran_payments(request, ep, user, role, params, data)
    if res == "records-history":
        return records_history(request, ep, user, role, params, data)
    if res == "reverse-acceptance-requests":
        return reverse_requests(request, ep, user, role, params, data)
    return None



def _branded_pdf_table(rows, month):
    """Records History PDF as a real table (2026-12-30d): columns
    Date | Receipt | Who | Action | To | Material | Qty |
    Amount (NGN) | Status, header repeated on every page."""
    def esc(s):
        return str(s if s is not None else "").replace(
            "\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    cols = [("Date", 62), ("Receipt", 62), ("Who", 92), ("Action", 150),
            ("To", 92), ("Material", 56), ("Qty", 40),
            ("Amount (NGN)", 78), ("Status", 70)]
    page_w, page_h, margin = 842, 595, 40
    usable = page_w - 2 * margin
    scale = usable / sum(w for _h, w in cols)
    widths = [w * scale for _h, w in cols]
    xs = []
    x = margin
    for w in widths:
        xs.append(x)
        x += w
    def cell(value, width, size=7.5):
        text = str(value if value is not None else "")
        text = text.encode("latin-1", "replace").decode("latin-1")
        max_chars = max(3, int(width / (size * 0.52)))
        return text if len(text) <= max_chars else text[:max_chars - 1] + "~"
    def row_values(r):
        return [r.get("date") or "", r.get("reference") or "",
                r.get("who") or "", r.get("what") or "",
                r.get("whom") or "", r.get("material") or "",
                r.get("quantity") or "", r.get("amount") or "",
                r.get("status") or ""]
    per_page = 34
    pages_rows = [rows[i:i + per_page]
                  for i in range(0, len(rows), per_page)] or [[]]
    objects = []
    def add(obj):
        objects.append(obj if isinstance(obj, bytes)
                       else obj.encode("latin-1", "replace"))
        return len(objects)
    font_id = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    bold_id = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    page_ids, content_ids = [], []
    for idx, page_rows in enumerate(pages_rows):
        stream = [
            "0.07 0.23 0.45 rg",
            f"0 {page_h - 58} {page_w} 58 re f",
            "1 1 1 rg",
            f"BT /F2 16 Tf {margin} {page_h - 36} Td (Noor-Am Foods) Tj ET",
            f"BT /F1 10 Tf {margin} {page_h - 50} Td "
            f"(Records History {month} - who did what, and to whom) Tj ET",
            "0.85 0.65 0.13 rg",
            f"0 {page_h - 62} {page_w} 4 re f",
        ]
        y = page_h - 84
        # header band
        stream.append("0.07 0.23 0.45 rg")
        stream.append(f"{margin} {y - 4} {usable} 16 re f")
        stream.append("1 1 1 rg")
        for (head, _w), cx, cw in zip(cols, xs, widths):
            stream.append(
                f"BT /F2 7.5 Tf {cx + 3:.1f} {y} Td "
                f"({esc(cell(head, cw - 6))}) Tj ET")
        y -= 18
        stream.append("0 0 0 rg")
        if not page_rows:
            stream.append(
                f"BT /F1 9 Tf {margin} {y} Td "
                f"(No records in this month.) Tj ET")
        for i, r in enumerate(page_rows):
            if i % 2 == 1:
                stream.append("0.94 0.96 0.98 rg")
                stream.append(f"{margin} {y - 3.5} {usable} 13 re f")
                stream.append("0 0 0 rg")
            for value, cx, cw in zip(row_values(r), xs, widths):
                stream.append(
                    f"BT /F1 7.5 Tf {cx + 3:.1f} {y} Td "
                    f"({esc(cell(value, cw - 6))}) Tj ET")
            stream.append("0.85 0.85 0.85 rg")
            stream.append(f"{margin} {y - 3.5} {usable} 0.5 re f")
            stream.append("0 0 0 rg")
            y -= 13
        stream.append(
            f"BT /F1 8 Tf {margin} 24 Td "
            f"(Page {idx + 1} of {len(pages_rows)}) Tj ET")
        data = "\n".join(stream).encode("latin-1", "replace")
        content_ids.append(add(b"<< /Length %d >>\nstream\n" % len(data)
                               + data + b"\nendstream"))
        page_ids.append(None)
    pages_id = len(objects) + len(page_ids) + 1
    for i, content_id in enumerate(content_ids):
        page_ids[i] = add(
            "<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] "
            "/Contents %d 0 R /Resources << /Font << /F1 %d 0 R "
            "/F2 %d 0 R >> >> >>"
            % (pages_id, page_w, page_h, content_id, font_id, bold_id))
    assert add("<< /Type /Pages /Kids [%s] /Count %d >>"
               % (" ".join("%d 0 R" % p for p in page_ids),
                  len(page_ids))) == pages_id
    catalog_id = add("<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%EOF\n"
            % (len(objects) + 1, catalog_id, xref))
    return bytes(out)


def _branded_pdf(lines, month):
    """Premium branded Records History PDF (stdlib only). Money is
    written NGN because the base-14 font has no naira glyph; the CSV
    carries the same figures."""
    def esc(t):
        return str(t).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    page_w, page_h, margin = 842, 595, 40
    wrapped = []
    for line in lines:
        text = str(line).encode("latin-1", "replace").decode("latin-1")
        while len(text) > 150:
            wrapped.append(text[:150]); text = "    " + text[150:]
        wrapped.append(text)
    per_page = 46
    pages = [wrapped[i:i + per_page]
             for i in range(0, len(wrapped), per_page)] or [[lines[0]]]
    objects = []
    def add(obj):
        objects.append(obj if isinstance(obj, bytes)
                       else obj.encode("latin-1", "replace"))
        return len(objects)
    font_id = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    bold_id = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    page_ids, content_ids = [], []
    for idx, page_lines in enumerate(pages):
        stream = [
            "0.07 0.23 0.45 rg",
            f"0 {page_h - 58} {page_w} 58 re f",
            "1 1 1 rg",
            f"BT /F2 16 Tf {margin} {page_h - 36} Td "
            f"(Noor-Am Foods) Tj ET",
            f"BT /F1 10 Tf {margin} {page_h - 50} Td "
            f"(Records History {month} - who did what, and to whom) Tj ET",
            "0.85 0.65 0.13 rg",
            f"0 {page_h - 62} {page_w} 4 re f",
            "0 0 0 rg",
            f"BT /F1 8 Tf {margin} {page_h - 84} Td 11 TL",
        ]
        for text in page_lines:
            stream.append(f"({esc(text)}) Tj T*")
        stream.append("ET")
        stream.append(f"BT /F1 8 Tf {margin} 24 Td "
                      f"(Page {idx + 1} of {len(pages)}) Tj ET")
        data = "\n".join(stream).encode("latin-1", "replace")
        content_ids.append(add(b"<< /Length %d >>\nstream\n" % len(data)
                               + data + b"\nendstream"))
        page_ids.append(None)
    pages_id = len(objects) + len(page_ids) + 1
    for i, content_id in enumerate(content_ids):
        page_ids[i] = add(
            "<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] "
            "/Contents %d 0 R /Resources << /Font << /F1 %d 0 R "
            "/F2 %d 0 R >> >> >>"
            % (pages_id, page_w, page_h, content_id, font_id, bold_id))
    assert add("<< /Type /Pages /Kids [%s] /Count %d >>"
               % (" ".join("%d 0 R" % p for p in page_ids),
                  len(page_ids))) == pages_id
    catalog_id = add("<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objects) + 1, catalog_id, xref))
    return bytes(out)
