"""Stage 2 (owner 2026-12-26): protect stock and money.

Block sending/using/selling/remitting more than held (plain 422
insufficient_balance with held/requested), MD opening balances set the
custody baseline first, zero/negative prices and quantities refused,
raw/cleaning custody moves, SM packs debit on team-give and sale.

Pending handovers RESERVE the sender's balance: goods stay in the
sender's custody until accept, but the same packs cannot be promised
twice while a handover is waiting.
"""
import uuid
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.utils import timezone

from . import auth as A
from . import enforcement as E

MATERIALS = ("wheat", "maize")


def _model(label):
    return apps.get_model(label)


def dec(value, default=None):
    if value in (None, ""):
        return default
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default
    return out if out.is_finite() else default


def _num(d):
    d = dec(d, Decimal("0"))
    return int(d) if d == d.to_integral_value() else float(d)


def insufficient(held, requested, what="stock"):
    held_d, req_d = dec(held, Decimal("0")), dec(requested, Decimal("0"))
    return E.ApiError(
        422, "insufficient_balance",
        f"Not enough {what} in hand: you hold {_num(held_d)} and "
        f"asked for {_num(req_d)}. Ask the MD to enter opening "
        f"balances if stock is missing.",
        {"held": [str(_num(held_d))], "requested": [str(_num(req_d))],
         "available": [str(_num(held_d))]})


def check_held(held, requested, what="stock"):
    if dec(requested, Decimal("0")) > dec(held, Decimal("0")):
        raise insufficient(held, requested, what)


# ------------------------------------------------------------- holdings ----
def bag_position(material, location):
    Position = _model("bag_stock.BagPosition")
    row = Position.objects.filter(material=material, location=location).first()
    return row.bags if row else 0


def _pending_sum(label, qty_field, **flt):
    Model = _model(label)
    return Model.objects.filter(**flt).aggregate(n=Sum(qty_field))["n"] or 0


def available_clean_bags(material):
    from .balances import pending_clean_bags
    return bag_position(material, "clean_store") - pending_clean_bags(material)


def production_packs(user_id, material, size):
    Stock = _model("bag_stock.FinishedProductionStock")
    row = Stock.objects.filter(officer_id=user_id, material=material,
                               pack_size_kg=size).first()
    held = row.packs if row else 0
    # Pending/partial finished handovers reserve unreceived packs.
    Handover = _model("bag_stock.FinishedHandover")
    reserved = 0
    for h in Handover.objects.filter(
            sent_by_id=user_id, material=material, pack_size_kg=size,
            status__in=("pending", "partial", "disputed")):
        reserved += h.packs - (h.received_packs or 0) \
            - (getattr(h, "returned_packs", 0) or 0) \
            - (getattr(h, "shortage_qty", 0) or 0)
    return held - reserved


def finished_packs(material, size):
    Stock = _model("bag_stock.FinishedStoreStock")
    row = Stock.objects.filter(material=material, pack_size_kg=size).first()
    held = row.packs if row else 0
    from .balances import pending_finished_packs
    return held - pending_finished_packs(material, size)


def staff_packs(user_id, material, size=Decimal("10")):
    Stock = _model("bag_stock.SalesManagerStock")
    row = Stock.objects.filter(officer_id=user_id, material=material,
                               pack_size_kg=size).first()
    return row.packs if row else 0


def bran_available(material):
    from .balances import pending_bran_bags
    from .custody import bran_balance
    return bran_balance(material)[material] - pending_bran_bags(material)


def money_available(user, role, source=None):
    if source == "bran":
        source = "bran_money"
    from .balances import money_pending
    if role == "gm" and source:
        from .balances import gm_money_pools
        pools = gm_money_pools(user)
        pool = pools.get(source)
        available = dec(pool["available"]) if pool else Decimal("0")
        # Unattributed opening money sits in the direct pool (so
        # cards/owed/send agree) but may be sent from any one
        # source, never spent twice across sources: the cap is the
        # pools' total Available, which counts it once.
        from .models import OpeningBalance
        opening = dec(OpeningBalance.objects.filter(
            staff_id=user.pk, balance_type="money").aggregate(
            n=Sum("delta"))["n"] or Decimal("0"))
        total_available = sum(
            (dec(p["available"]) for p in pools.values()),
            Decimal("0"))
        extra = Decimal("0") if source == "direct_sales" else opening
        return max(Decimal("0"), min(available + extra,
                                     total_available))
    from .custody import money_in_hand
    return money_in_hand(user, role) - money_pending(user.pk)


# ------------------------------------------------- zero/negative guard ----
POSITIVE_FIELDS = (
    "bags", "packs", "quantity", "qty", "qty_sold", "qty_given",
    "issued_bags", "num_bags", "clean_bags", "input_bags_accounted",
    "received_packs", "received_qty", "qty_received", "bags_used",
    "powder_kg", "powder_used_kg", "flour_kg", "pack_size_kg",
    "price", "price_per_unit", "unit_price", "price_per_sack",
    "cost_per_bag", "amount", "total", "total_sale_value",
    "approx_weight_kg", "weight_kg", "clean_weight_kg",
    "target_packs", "reward_amount",
)
NONNEGATIVE_FIELDS = (
    "qty_returned", "qty_pieces_sold", "qty_pieces_returned",
    "counted_packs", "amount_paid", "paid_now", "balance",
    "amount_received_cash", "amount_received_transfer", "loss_weight_kg",
    "default_limit",
    "shortage_qty", "amount_received", "money_received",
)
# Packs/bags are whole numbers (Sarah item 19); kg/money may decimal.
WHOLE_FIELDS = (
    "bags", "packs", "quantity", "qty", "qty_sold", "qty_given",
    "issued_bags", "num_bags", "clean_bags", "input_bags_accounted",
    "received_packs", "received_qty", "qty_received", "bags_used",
    "qty_returned", "qty_pieces_sold", "qty_pieces_returned",
    "qty_sacks", "confirmed_bags", "received_bags", "counted_packs",
    "shortage_qty", "powder_bags", "powder_used_bags", "target_packs",
)


def validate_positive(data):
    fields = {}
    for name in POSITIVE_FIELDS:
        if data.get(name) is not None:
            value = dec(data.get(name))
            if value is None or value <= 0:
                fields[name] = ["Enter a number greater than zero."]
    for name in NONNEGATIVE_FIELDS:
        if data.get(name) is not None:
            value = dec(data.get(name))
            if value is None or value < 0:
                fields[name] = ["Enter zero or a positive number."]
    for name in WHOLE_FIELDS:
        if data.get(name) is not None:
            value = dec(data.get(name))
            if value is None or value != value.to_integral_value():
                fields[name] = ["Enter a whole number."]
    if fields:
        raise E.ApiError(422, "validation_failed",
                         "Quantities and prices must be greater than zero.",
                         fields)


# ------------------------------------------------------- create checks ----
def _material(data):
    return str(data.get("material") or data.get("material_type")
               or "").strip().lower()


def _size(data):
    return dec(data.get("pack_size_kg") or data.get("pack_size")
               or str(data.get("product_size") or "10").replace("kg", ""),
               Decimal("10"))


def _qty(data, *names):
    for name in names:
        if data.get(name) is not None:
            return dec(data.get(name), Decimal("0"))
    return Decimal("0")


def check_create(ep, data, user, role):
    """Pre-create balance/positivity checks. Raises E.ApiError."""
    res = ep["resource"]
    if ep["method"] not in ("POST", "PUT", "PATCH"):
        return
    validate_positive(data)
    material = _material(data)
    size = _size(data)

    if res == "cleaning-jobs" and ep["kind"] == "create":
        check_held(bag_position(material, "raw_store"),
                   _qty(data, "issued_bags", "bags"), f"raw {material} bags")
    elif res == "production-handovers" and ep["kind"] == "create":
        check_held(available_clean_bags(material),
                   _qty(data, "bags"), f"clean {material} bags")
    elif res == "finished-handovers" and ep["kind"] == "create":
        check_held(production_packs(user.pk, material, size),
                   _qty(data, "packs"), f"{material} packs")
    elif res in ("sales-handovers", "direct-sales-issues") \
            and ep["kind"] == "create":
        check_held(finished_packs(material, size),
                   _qty(data, "packs"), f"{material} packs in store")
    elif res == "warehouse-deliveries" and ep["kind"] == "create":
        check_held(finished_packs(material or "maize", size),
                   _qty(data, "quantity", "packs", "qty"),
                   f"{material} packs in store")
    elif res == "distributions" and ep["kind"] == "create":
        check_held(staff_packs(user.pk, material, size),
                   _qty(data, "qty_given", "packs", "quantity"),
                   f"{material} packs")
    elif res == "reported-sales" and ep["kind"] == "create":
        check_held(staff_packs(user.pk, material, size),
                   _qty(data, "packs", "qty_sold"), f"{material} packs")
    elif res == "direct-sales" and ep["kind"] == "create":
        check_held(staff_packs(user.pk, material, size),
                   _qty(data, "qty_sold", "packs", "quantity"),
                   f"{material} packs")
    elif res == "money-handovers" and ep["kind"] == "create":
        source = str(data.get("source") or data.get("money_source")
                     or data.get("source_type") or "").strip().lower()
        source = {"sales_manager": "sales_manager_money",
                  "manager_sales": "sales_manager_money",
                  "direct": "direct_sales",
                  "direct_sale": "direct_sales",
                  # App dropdown value "Bran" / source "bran"
                  # lands on the bran_money pool.
                  "bran": "bran_money"}.get(source, source)
        if role == "gm":
            # GM Send to MD: choose the pool; capped at that pool.
            if source not in ("direct_sales", "sales_manager_money",
                              "bran_money"):
                from .balances import gm_money_pools
                pools = gm_money_pools(user)
                raise E.ApiError(
                    422, "validation_failed",
                    "Choose whether this money is from direct sales, "
                    "sales manager money or bran.",
                    {"source": ["Choose direct_sales, "
                                "sales_manager_money or bran_money."],
                     "direct_sales_balance": [
                         str(pools["direct_sales"]["available"])],
                     "sales_manager_money_balance": [
                         str(pools["sales_manager_money"]["available"])],
                     "bran_money_balance": [
                         str(pools["bran_money"]["available"])],
                     "bran_balance": [
                         str(pools["bran_money"]["available"])]})
            data["source"] = source
            check_held(money_available(user, role, source),
                       _qty(data, "amount"),
                       {"direct_sales": "direct sales money",
                        "sales_manager_money": "sales manager money",
                        "bran_money": "bran money"}[source])
        else:
            if role == "sales_manager":
                data["source"] = "sales_manager_money"
            check_held(money_available(user, role), _qty(data, "amount"),
                       "company money")
    elif res == "bran-collections" and ep["kind"] == "create":
        check_held(bran_available(material), _qty(data, "bags", "qty_sacks"),
                   f"bran {material} bags")
    elif res == "bran" and ep["path"].endswith("/bran/sales/"):
        check_held(bran_available(material),
                   _qty(data, "qty_sacks", "bags"), f"bran {material} bags")
    elif res == "prices":
        price = dec(data.get("price_per_unit") or data.get("price")
                    or data.get("unit_price"))
        if price is None or price <= 0:
            raise E.ApiError(422, "validation_failed",
                             "Price must be greater than zero.",
                             {"price_per_unit":
                              ["Enter a price greater than zero."]})


def check_cleaning_return(job, data):
    """Sarah 16-19: never more than remaining with the cleaner;
    Partial == remaining and Final < remaining refused with her exact
    messages; Final short closes only with shortage_confirmed."""
    if job is None:
        return
    if job.status in ("closed", "closed_with_shortage",
                      "shortage_waiting_md"):
        raise E.ApiError(409, "invalid_transition",
                         "This cleaning job is closed. Returns cannot "
                         "be added to it.",
                         {"status": ["Closed."]})
    from .handover_ops import validate_entry, whole_qty
    clean = whole_qty(data.get("clean_bags", data.get("bags")), "clean_bags")
    already = job.returns.aggregate(n=Sum("clean_bags"))["n"] or 0
    remaining = job.issued_bags - already - (job.shortage_qty or 0)
    entry_data = dict(data)
    if data.get("return_type"):
        entry_data["entry_type"] = data["return_type"]
    validate_entry(remaining, clean, entry_data, goods=True,
                   field="clean_bags")
    accounted = data.get("input_bags_accounted")
    if accounted is not None and dec(accounted, Decimal("0")) <= 0:
        raise E.ApiError(422, "validation_failed",
                         "Enter the bags accounted for.",
                         {"input_bags_accounted":
                          ["Enter a number greater than zero."]})


def check_team_result(distribution, data):
    if distribution is None:
        return
    # Member goods in hand for this distribution (corrected results
    # excluded; loose pieces count as tenths of a pack).
    from .team_sales import distribution_remaining
    team_held = distribution_remaining(distribution)
    sold = int(_qty(data, "qty_sold"))
    returned = int(_qty(data, "qty_returned"))
    pieces_sold = int(_qty(data, "qty_pieces_sold"))
    pieces_returned = int(_qty(data, "qty_pieces_returned"))
    equiv = (Decimal(sold + returned)
             + Decimal(pieces_sold + pieces_returned) / 10)
    if sold < 0 or returned < 0 or equiv <= 0:
        raise E.ApiError(422, "validation_failed",
                         "Enter packs sold or returned.",
                         {"qty_sold": ["Enter sold or returned packs."]})
    check_held(team_held, equiv, "packs with the team member")


# ------------------------------------------------------- post-create ----
def _move_bags(material, source, destination, bags, actor, kind, **ref):
    Position = _model("bag_stock.BagPosition")
    Movement = _model("bag_stock.BagMovement")
    from datetime import date as _date
    if source:
        from .handover_ops import debit as _debit
        _debit("bag_stock.BagPosition", "bags", int(bags),
               f"{material} bags", material=material, location=source)
    if destination:
        pos, _ = Position.objects.get_or_create(
            material=material, location=destination)
        pos.bags += int(bags)
        pos.save(update_fields=["bags"])
    Movement.objects.create(
        material=material, from_location=source or "",
        to_location=destination or "", bags=int(bags),
        occurred_on=_date.today(), recorded_by=actor, kind=kind, **ref)


def _debit_staff_packs(user_id, material, size, packs):
    from .handover_ops import debit as _debit
    _debit("bag_stock.SalesManagerStock", "packs", int(packs),
           f"{material} packs", officer_id=user_id, material=material,
           pack_size_kg=size)


def _credit_staff_packs(user_id, material, size, packs):
    from .handover_ops import credit as _credit
    _credit("bag_stock.SalesManagerStock", "packs", int(packs),
            officer_id=user_id, material=material, pack_size_kg=size)


def post_create(ep, obj, data, user, role):
    """Custody moves that happen at create (immediate, not handover)."""
    res = ep["resource"]
    with transaction.atomic():
        if res == "raw-receipts":
            _move_bags(obj.material_type, None, "raw_store", obj.num_bags,
                       user, "receipt", receipt_id=obj.pk)
        elif res == "cleaning-jobs" and ep["kind"] == "create":
            if obj.status != "in_progress":
                obj.status = "in_progress"; obj.save(update_fields=["status"])
            _move_bags(obj.material, "raw_store", "cleaning",
                       obj.issued_bags, user, "cleaning_issue",
                       cleaning_job_id=obj.pk)
        elif res == "distributions" and ep["kind"] == "create":
            _debit_staff_packs(user.pk, obj.material_type, _size(data),
                               obj.qty_given)
        elif res == "reported-sales":
            _debit_staff_packs(user.pk, obj.material,
                               dec(obj.pack_size_kg, Decimal("10")),
                               obj.packs)


def post_team_result(distribution, result, user):
    """Team result: sold packs are gone (debited at give, not again);
    returned packs come back to the sales manager."""
    if result.qty_returned:
        _credit_staff_packs(user.pk, result.material_type,
                            Decimal("10"), result.qty_returned)


def post_cleaning_return(job, ret, user):
    """Returns debit cleaning, credit clean store (clean bags only;
    count difference is recorded/flagged by the close flow)."""
    if ret.clean_bags:
        _move_bags(job.material, "cleaning", "clean_store",
                   ret.clean_bags, user, "cleaning_output",
                   cleaning_job_id=job.pk, cleaning_return_id=ret.pk)


# ---------------------------------------------------- opening balances ----
OPENING_TYPES = {
    "raw_bags": "raw_bags", "raw": "raw_bags",
    "cleaning_bags": "cleaning_bags", "cleaning": "cleaning_bags",
    "clean_bags": "clean_bags", "clean": "clean_bags",
    "bran_bags": "bran_bags", "bran": "bran_bags",
    "production_bags": "production_bags",
    "clean_bags_in_hand": "production_bags",
    "flour_kg": "flour_kg", "milled_flour": "flour_kg",
    "production_packs": "production_packs",
    "finished_packs": "finished_packs",
    "finished_store_packs": "finished_packs",
    "packs": "packs", "packs_in_hand": "packs", "goods": "packs",
    "money": "money", "money_in_hand": "money",
    "company_money": "money",
}


def _err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message,
                         "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def _ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}
    body.update(extra)
    return JsonResponse(body, status=status)


def _opening_out(row):
    return {"id": row.pk, "staff_id": row.staff_id,
            "balance_type": row.balance_type, "material": row.material,
            "pack_size_kg": _num(row.pack_size_kg),
            "quantity": _num(row.quantity), "delta": _num(row.delta),
            "entered_by": row.entered_by_id, "note": row.note,
            "created_at": row.created_at.isoformat()
            if row.created_at else None}


def _current_opening_value(staff, balance_type, material, size, role=None):
    if balance_type == "raw_bags":
        return Decimal(bag_position(material, "raw_store"))
    if balance_type == "cleaning_bags":
        return Decimal(bag_position(material, "cleaning"))
    if balance_type == "clean_bags":
        return Decimal(bag_position(material, "clean_store"))
    if balance_type == "bran_bags":
        from .custody import bran_balance
        return Decimal(bran_balance(material)[material])
    if balance_type == "production_bags":
        Holding = _model("bag_stock.ProductionHolding")
        row = Holding.objects.filter(officer_id=staff.pk,
                                     material=material).first()
        return Decimal(row.bags if row else 0)
    if balance_type == "flour_kg":
        Powder = _model("bag_stock.PowderHolding")
        row = Powder.objects.filter(officer_id=staff.pk,
                                    material=material).first()
        return dec(row.kg, Decimal("0")) if row else Decimal("0")
    if balance_type == "production_packs":
        Stock = _model("bag_stock.FinishedProductionStock")
        row = Stock.objects.filter(officer_id=staff.pk, material=material,
                                   pack_size_kg=size).first()
        return Decimal(row.packs if row else 0)
    if balance_type == "finished_packs":
        Stock = _model("bag_stock.FinishedStoreStock")
        row = Stock.objects.filter(material=material,
                                   pack_size_kg=size).first()
        return Decimal(row.packs if row else 0)
    if balance_type == "packs":
        return Decimal(staff_packs(staff.pk, material, size))
    if balance_type == "money":
        from .custody import money_in_hand
        return money_in_hand(staff, role or A.role_of(staff))
    return Decimal("0")


def _apply_opening(staff, balance_type, material, size, target, delta):
    if balance_type in ("raw_bags", "cleaning_bags", "clean_bags"):
        location = {"raw_bags": "raw_store", "cleaning_bags": "cleaning",
                    "clean_bags": "clean_store"}[balance_type]
        Position = _model("bag_stock.BagPosition")
        pos, _ = Position.objects.get_or_create(material=material,
                                                location=location)
        pos.bags = int(target)
        pos.save(update_fields=["bags"])
    elif balance_type == "production_bags":
        Holding = _model("bag_stock.ProductionHolding")
        row, _ = Holding.objects.get_or_create(officer_id=staff.pk,
                                               material=material)
        row.bags = int(target)
        row.save(update_fields=["bags"])
    elif balance_type == "flour_kg":
        Powder = _model("bag_stock.PowderHolding")
        row, _ = Powder.objects.get_or_create(officer_id=staff.pk,
                                              material=material)
        row.kg = target
        row.save(update_fields=["kg"])
    elif balance_type == "production_packs":
        Stock = _model("bag_stock.FinishedProductionStock")
        row, _ = Stock.objects.get_or_create(
            officer_id=staff.pk, material=material, pack_size_kg=size)
        row.packs = int(target)
        row.save(update_fields=["packs"])
    elif balance_type == "finished_packs":
        Stock = _model("bag_stock.FinishedStoreStock")
        row, _ = Stock.objects.get_or_create(material=material,
                                             pack_size_kg=size)
        row.packs = int(target)
        row.save(update_fields=["packs"])
    elif balance_type == "packs":
        Stock = _model("bag_stock.SalesManagerStock")
        row, _ = Stock.objects.get_or_create(
            officer_id=staff.pk, material=material, pack_size_kg=size)
        row.packs = int(target)
        row.save(update_fields=["packs"])
    # bran_bags / money are derived balances: the stored delta on the
    # OpeningBalance row is added by bran_balance()/money_in_hand().


def opening_balances(request, ep, user, role, data, pid):
    """MD opening balances: POST sets a staff custody baseline
    (MD-only, audited, no signing); GET lists entries."""
    from .models import OpeningBalance
    if role != "md":
        return _err(403, "forbidden_role",
                    "Only the MD enters opening balances.")
    if ep["method"] == "GET":
        rows = OpeningBalance.objects.all()[:500]
        return _ok([_opening_out(r) for r in rows])
    # Signing removed: MD role check above is the gate.

    entries = data.get("entries") if isinstance(data.get("entries"), list) \
        else [data]
    created = []
    with transaction.atomic():
        for entry in entries:
            if not isinstance(entry, dict):
                return _err(422, "validation_failed", "Check the entries.",
                            {"entries": ["Each entry must be an object."]})
            staff_id = entry.get("staff_id") or entry.get("staff") \
                or entry.get("user_id")
            staff = A.user_model().objects.filter(pk=staff_id).first() \
                if str(staff_id or "").isdigit() else None
            balance_type = OPENING_TYPES.get(
                str(entry.get("balance_type") or entry.get("type")
                    or "").strip().lower())
            material = str(entry.get("material")
                           or entry.get("material_type") or "").lower()
            if balance_type == "money" and material not in MATERIALS:
                material = ""
            quantity = dec(entry.get("quantity", entry.get("amount")))
            size = dec(entry.get("pack_size_kg"), Decimal("10"))
            fields = {}
            if staff is None:
                fields["staff_id"] = ["Choose the staff member."]
            if balance_type is None:
                fields["balance_type"] = [
                    "Use raw_bags, cleaning_bags, clean_bags, bran_bags, "
                    "production_bags, flour_kg, production_packs, "
                    "finished_packs, packs, or money."]
            if balance_type != "money" and material not in MATERIALS:
                fields["material"] = ["Choose wheat or maize."]
            if quantity is None or quantity < 0:
                fields["quantity"] = ["Enter zero or a positive balance."]
            if size is None or size <= 0:
                fields["pack_size_kg"] = ["Enter the pack size."]
            if fields:
                return _err(422, "validation_failed", "Check the fields.",
                            fields)
            current = _current_opening_value(staff, balance_type,
                                             material, size)
            delta = quantity - current
            row = OpeningBalance.objects.create(
                staff_id=staff.pk, balance_type=balance_type,
                material=material, pack_size_kg=size, quantity=quantity,
                delta=delta, entered_by_id=user.pk,
                note=str(entry.get("note") or "")[:500])
            _apply_opening(staff, balance_type, material, size,
                           quantity, delta)
            created.append(row)
            try:
                AuditLog = _model("audit.AuditLog")
                AuditLog.objects.create(
                    user_id=user.pk,
                    user_name=getattr(user, "full_name", "") or "",
                    user_role=role or "", module="api_v1",
                    action="opening_balance",
                    object_type="accounts.User", object_id=str(staff.pk),
                    description=(f"MD set opening {balance_type} "
                                 f"{material} = {quantity} for "
                                 f"{getattr(staff, 'full_name', staff.pk)} "
                                 f"(was {current})."))
            except Exception:
                pass
    return _ok([_opening_out(r) for r in created], 201)
