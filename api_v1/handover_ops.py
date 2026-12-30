"""Handover entry rules (Sarah 2026-12-29, items 11-19, 25, 29).

One place for: Available->Pending part-accept, Partial/Full/Final
entry validation with Sarah's exact messages, shortage closure
(goods only), pre-acceptance sender edit, and receiver
reverse-acceptance. Every stock move is atomic with row locks and
refuses on shortfall -- no clamp-to-zero, no phantom stock, errors
propagate to the caller as plain 422s.
"""
import logging
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from . import enforcement as E

_log = logging.getLogger(__name__)

PARTIAL_IS_FULL = "This is full, not partial."
FULL_IS_PARTIAL = "This is partial, not full."
SHORTAGE_STATUS = "shortage_waiting_md"
SHORTAGE_LABEL = "Shortage: waiting for MD"
SHORTAGE_CLOSED_STATUS = "closed_with_shortage"
SHORTAGE_CLOSED_LABEL = "Closed with shortage"

# resource -> (model, sent field, received field, returned field|None,
#              sender id attr, receiver id attr|None, accepted status)
GOODS = {
    "production-handovers": ("bag_stock.ProductionTransfer", "bags",
                             "received_bags", None, "sent_by_id",
                             "recipient_id", "accepted"),
    "finished-handovers": ("bag_stock.FinishedHandover", "packs",
                           "received_packs", "returned_packs", "sent_by_id",
                           "recipient_id", "accepted"),
    "sales-handovers": ("bag_stock.SalesGoodsHandover", "packs",
                        "received_packs", None, "sent_by_id",
                        "recipient_id", "received"),
    "direct-sales-issues": ("bag_stock.SalesGoodsHandover", "packs",
                            "received_packs", None, "sent_by_id",
                            "recipient_id", "received"),
    "warehouse-deliveries": ("finished_store.WarehouseDelivery", "quantity",
                             "received_quantity", None, "recorded_by_id",
                             None, "accepted"),
}
OPEN_STATUSES = ("pending", "partial", "disputed")


def _model(label):
    return apps.get_model(label)


def _notify(event, **kw):
    try:
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        _log.exception("notification failed: %s", event)
        return None


def _user(uid):
    if not uid:
        return None
    return _model("accounts.User").objects.filter(pk=uid).first()


def whole_qty(value, field="quantity"):
    """Packs/bags are whole numbers; decimals/negatives refused."""
    if isinstance(value, bool) or value in (None, ""):
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter a whole number."]})
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter a whole number."]})
    if not d.is_finite() or d != d.to_integral_value() or d < 0:
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter a whole number, zero or more."]})
    return int(d)


def money_qty(value, field="amount"):
    if isinstance(value, bool) or value in (None, ""):
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter the amount."]})
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter the amount."]})
    if not d.is_finite() or d < 0:
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter zero or a positive amount."]})
    return d


def entry_type_of(data):
    raw = str(data.get("entry_type") or data.get("receipt_type")
              or data.get("return_type") or data.get("payment_status")
              or data.get("payment_type") or data.get("type")
              or "").strip().lower()
    if raw in ("partial", "part", "part_received", "partly"):
        return "partial"
    if raw in ("full", "final", "complete", "completed"):
        return "full"
    if data.get("is_final") is True or str(
            data.get("is_final")).lower() in ("true", "1", "yes"):
        return "full"
    if data.get("is_final") is False:
        return "partial"
    return None


def shortage_confirmed(data):
    for key in ("shortage_confirmed", "shortage", "confirm_shortage",
                "closed_with_shortage"):
        v = data.get(key)
        if v is True or str(v).lower() in ("true", "1", "yes"):
            return True
    return False


def validate_entry(remaining, qty, data, *, goods=True, field="quantity"):
    """Sarah items 16-19. Returns (entry_type, shortage_qty).

    Never more than expected/remaining. Partial == expected and
    Full/Final < expected are refused with her exact messages --
    unless a goods shortage is confirmed, which closes the remainder
    as shortage. Payments (goods=False) never get shortage closure.
    """
    remaining_d, qty_d = Decimal(str(remaining)), Decimal(str(qty))
    if qty_d < 0:
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {field: ["Enter zero or a positive number."]})
    if qty_d > remaining_d:
        raise E.ApiError(
            422, "partial_exceeds_sent",
            "Received quantity is more than what was sent.",
            {field: ["More than the quantity sent."],
             "expected": [str(remaining)], "requested": [str(qty)]})
    entry = entry_type_of(data)
    shortage = shortage_confirmed(data) if goods else False
    if shortage and entry != "full":
        raise E.ApiError(422, "validation_failed",
                         "Shortage can only close a Full/Final entry.",
                         {"entry_type": ["Choose Full/Final for a "
                                         "shortage."]})
    if shortage and qty_d == remaining_d:
        raise E.ApiError(422, "validation_failed", "Check the fields.",
                         {"shortage_confirmed": [
                             "Nothing is short. This is the full quantity."]})
    if entry == "partial" and qty_d == remaining_d:
        raise E.ApiError(422, "validation_failed", PARTIAL_IS_FULL,
                         {field: [PARTIAL_IS_FULL]})
    if entry == "full" and qty_d < remaining_d and not shortage:
        raise E.ApiError(422, "validation_failed", FULL_IS_PARTIAL,
                         {field: [FULL_IS_PARTIAL]})
    if shortage:
        return "full", remaining_d - qty_d
    if entry is None:
        entry = "full" if qty_d == remaining_d else "partial"
    return entry, Decimal("0")


def remaining_of(resource, obj):
    _label, sent, received, returned, *_ = GOODS[resource]
    left = int(getattr(obj, sent) or 0) \
        - int(getattr(obj, received, 0) or 0) \
        - int(getattr(obj, "shortage_qty", 0) or 0)
    if returned:
        left -= int(getattr(obj, returned, 0) or 0)
    return left


# ------------------------------------------------------- stock moves -----
def _locked_row(model_label, defaults=None, **flt):
    Model = _model(model_label)
    row, _created = Model.objects.get_or_create(
        defaults=defaults or {}, **flt)
    return Model.objects.select_for_update().get(pk=row.pk)


def debit(model_label, field, qty, what, **flt):
    """Debit exactly qty or refuse. Never clamps, never invents stock."""
    qty = int(qty)
    if qty == 0:
        return None
    row = _locked_row(model_label, **flt)
    held = int(getattr(row, field) or 0)
    if qty > held:
        from .stage2 import insufficient
        raise insufficient(held, qty, what)
    setattr(row, field, held - qty)
    row.save(update_fields=[field])
    return row


def credit(model_label, field, qty, **flt):
    qty = int(qty)
    if qty == 0:
        return None
    row = _locked_row(model_label, **flt)
    setattr(row, field, int(getattr(row, field) or 0) + qty)
    row.save(update_fields=[field])
    return row


def _size_of(obj):
    raw = getattr(obj, "pack_size_kg", None) or getattr(
        obj, "product_size", "10kg")
    return Decimal(str(raw).replace("kg", "") or "10")


def _material_of(obj):
    return getattr(obj, "material", None) or getattr(
        obj, "material_type", None)


def move_accepted(resource, obj, qty):
    """Sender stock -> receiver stock for the accepted part only."""
    mat, size = _material_of(obj), _size_of(obj)
    if resource == "production-handovers":
        debit("bag_stock.BagPosition", "bags", qty,
              f"clean {mat} bags", material=mat, location="clean_store")
        credit("bag_stock.BagPosition", "bags", qty,
               material=mat, location="production")
        credit("bag_stock.ProductionHolding", "bags", qty,
               officer_id=obj.recipient_id, material=mat)
    elif resource == "finished-handovers":
        debit("bag_stock.FinishedProductionStock", "packs", qty,
              f"{mat} packs", officer_id=obj.sent_by_id, material=mat,
              pack_size_kg=size)
        credit("bag_stock.FinishedStoreStock", "packs", qty,
               material=mat, pack_size_kg=size)
    elif resource in ("sales-handovers", "direct-sales-issues"):
        debit("bag_stock.FinishedStoreStock", "packs", qty,
              f"{mat} packs in store", material=mat, pack_size_kg=size)
        credit("bag_stock.SalesManagerStock", "packs", qty,
               officer_id=obj.recipient_id, material=mat, pack_size_kg=size)
    elif resource == "warehouse-deliveries":
        debit("bag_stock.FinishedStoreStock", "packs", qty,
              f"{mat} packs in store", material=mat, pack_size_kg=size)


def move_shortage(resource, obj, qty):
    """Shortage leaves the sender's total for good; never to receiver."""
    mat, size = _material_of(obj), _size_of(obj)
    if resource == "production-handovers":
        debit("bag_stock.BagPosition", "bags", qty,
              f"clean {mat} bags", material=mat, location="clean_store")
    elif resource == "finished-handovers":
        debit("bag_stock.FinishedProductionStock", "packs", qty,
              f"{mat} packs", officer_id=obj.sent_by_id, material=mat,
              pack_size_kg=size)
    elif resource in ("sales-handovers", "direct-sales-issues",
                      "warehouse-deliveries"):
        debit("bag_stock.FinishedStoreStock", "packs", qty,
              f"{mat} packs in store", material=mat, pack_size_kg=size)


def move_reversed(resource, obj, qty):
    """Receiver stock -> sender stock (reverse-acceptance). Refuses if
    the receiver has already used/sold/sent the goods onward."""
    mat, size = _material_of(obj), _size_of(obj)
    if resource == "production-handovers":
        debit("bag_stock.ProductionHolding", "bags", qty,
              f"clean {mat} bags in hand", officer_id=obj.recipient_id,
              material=mat)
        debit("bag_stock.BagPosition", "bags", qty,
              f"production {mat} bags", material=mat, location="production")
        credit("bag_stock.BagPosition", "bags", qty,
               material=mat, location="clean_store")
    elif resource == "finished-handovers":
        debit("bag_stock.FinishedStoreStock", "packs", qty,
              f"{mat} packs in store", material=mat, pack_size_kg=size)
        credit("bag_stock.FinishedProductionStock", "packs", qty,
               officer_id=obj.sent_by_id, material=mat, pack_size_kg=size)
    elif resource in ("sales-handovers", "direct-sales-issues"):
        debit("bag_stock.SalesManagerStock", "packs", qty,
              f"{mat} packs in hand", officer_id=obj.recipient_id,
              material=mat, pack_size_kg=size)
        credit("bag_stock.FinishedStoreStock", "packs", qty,
               material=mat, pack_size_kg=size)
    elif resource == "warehouse-deliveries":
        credit("bag_stock.FinishedStoreStock", "packs", qty,
               material=mat, pack_size_kg=size)


# ------------------------------------------------------------- accept ----
def accept_goods(resource, pid, data, user, role):
    """Receiver accepts all/part; remainder stays Pending, or closes
    with shortage when confirmed. Returns the updated object."""
    label, sent_f, recv_f, _ret, sender_attr, receiver_attr, done = \
        GOODS[resource]
    Model = _model(label)
    with transaction.atomic():
        obj = Model.objects.select_for_update().filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if obj is None:
            raise E.ApiError(404, "not_found", "Record not found.")
        if receiver_attr and getattr(obj, receiver_attr) != user.pk:
            raise E.ApiError(403, "wrong_receiver",
                             "Only the named receiver can accept this "
                             "handover.")
        if resource == "warehouse-deliveries" and role != "gm":
            raise E.ApiError(403, "forbidden_role",
                             "Only the General Manager verifies warehouse "
                             "deliveries.")
        if obj.status not in OPEN_STATUSES:
            raise E.ApiError(409, "invalid_transition",
                             f"This handover is already {obj.status}.",
                             {"current_status": [obj.status]})
        remaining = remaining_of(resource, obj)
        raw_qty = next((data[k] for k in (
            "received_qty", "received_quantity", "received_packs",
            "received_bags", "confirmed_bags",
            "qty_received", "quantity", "packs", "bags", "qty")
            if data.get(k) not in (None, "")), None)
        qty = remaining if raw_qty is None else whole_qty(
            raw_qty, "received_qty")
        _entry, shortage = validate_entry(remaining, qty, data, goods=True,
                                          field="received_qty")
        shortage = int(shortage)
        # Stock first, inside the same transaction: a shortfall rolls
        # the whole accept back -- no phantom credit, no status move.
        move_accepted(resource, obj, qty)
        if shortage:
            move_shortage(resource, obj, shortage)
        setattr(obj, recv_f, int(getattr(obj, recv_f) or 0) + qty)
        now = timezone.now()
        if shortage:
            obj.shortage_qty = int(obj.shortage_qty or 0) + shortage
            obj.shortage_reason = str(
                data.get("shortage_reason") or data.get("reason")
                or data.get("note") or "")[:500]
            obj.shortage_by_id = user.pk
            obj.shortage_by_name = getattr(user, "full_name", "") or ""
            obj.shortage_at = now
            obj.status = SHORTAGE_STATUS
        elif remaining - qty > 0:
            obj.status = "partial"
        else:
            obj.status = done
        for attr in ("decision_by_id", "decided_by_id"):
            if hasattr(obj, attr):
                setattr(obj, attr, user.pk)
        if hasattr(obj, "decided_at"):
            obj.decided_at = now
        if resource == "warehouse-deliveries":
            obj.confirmed_at = now
            obj.confirmed_by_name = getattr(user, "full_name", "") or ""
            if data.get("note") or data.get("confirm_note"):
                obj.confirm_note = str(
                    data.get("note") or data.get("confirm_note"))
        obj.save()
    sender = _user(getattr(obj, sender_attr, None))
    if obj.status == SHORTAGE_STATUS:
        _notify("needs_review", actor=user, sender=sender, receiver=sender,
                extra_roles=("md",),
                extra_users=(sender,) if sender else (),
                reference=f"api:{resource}:{obj.pk}",
                dedupe_suffix=f"shortage_waiting_md:{obj.shortage_at.isoformat() if obj.shortage_at else obj.pk}",
                payload={"resource": resource, "record_id": obj.pk,
                         "material": _material_of(obj),
                         "shortage_qty": obj.shortage_qty,
                         "shortage_reason": obj.shortage_reason,
                         "responsible": obj.shortage_by_name,
                         "status": SHORTAGE_STATUS,
                         "status_label": SHORTAGE_LABEL})
    return obj


# ---------------------------------------------------- reverse-accept -----
def _validate_reversible(resource, pid, user, role):
    if resource == "money-handovers":
        Handover = _model("commerce.MoneyHandover")
        obj = Handover.objects.filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if obj is None:
            raise E.ApiError(404, "not_found", "Record not found.")
        if obj.recipient_id != user.pk:
            raise E.ApiError(403, "wrong_receiver",
                             "Only the receiver can reverse this handover.")
        if obj.status not in ("confirmed", "review"):
            raise E.ApiError(409, "invalid_transition",
                             f"This handover is {obj.status}; only an "
                             "accepted handover can be reversed.",
                             {"current_status": [obj.status]})
        return obj
    if resource not in GOODS:
        raise E.ApiError(422, "validation_failed",
                         "This record cannot be reversed here.",
                         {"resource": ["Not reversible."]})
    label, _s, _r, _x, _sender, receiver_attr, _done = GOODS[resource]
    Model = _model(label)
    obj = Model.objects.filter(pk=pid).first() \
        if str(pid).isdigit() else None
    if obj is None:
        raise E.ApiError(404, "not_found", "Record not found.")
    if receiver_attr and getattr(obj, receiver_attr) != user.pk:
        raise E.ApiError(403, "wrong_receiver",
                         "Only the receiver can reverse this handover.")
    if resource == "warehouse-deliveries" and role != "gm":
        raise E.ApiError(403, "forbidden_role",
                         "Only the General Manager reverses warehouse "
                         "deliveries.")
    if obj.status not in ("accepted", "received", "partial",
                          SHORTAGE_CLOSED_STATUS):
        raise E.ApiError(409, "invalid_transition",
                         f"This handover is {obj.status}; only an "
                         "accepted handover can be reversed.",
                         {"current_status": [obj.status]})
    return obj


def reverse_acceptance(resource, pid, data, user, role, md_approved=False):
    """Receiver reverses an acceptance and rejects: goods/money return
    to the sender (sender then confirm-return closes it). Reason
    required; refuses rather than going negative if used onward."""
    reason = str(data.get("reason") or data.get("note") or "").strip()
    if not reason:
        raise E.ApiError(422, "reason_required",
                         "Write the reason for reversing.",
                         {"reason": ["Reason is required."]})
    if not md_approved:
        # Reverse acceptance is a request waiting for the MD: validate
        # the receiver/status, create the request, move nothing.
        obj = _validate_reversible(resource, pid, user, role)
        from .contract_b import request_reverse
        req, _created = request_reverse(resource, int(pid), reason, user)
        obj._reverse_request = req
        obj._reverse_waiting_md = True
        return obj
    if resource == "money-handovers":
        return _reverse_money(pid, reason, user)
    if resource not in GOODS:
        raise E.ApiError(422, "validation_failed",
                         "This record cannot be reversed here.",
                         {"resource": ["Not reversible."]})
    label, sent_f, recv_f, _r, sender_attr, receiver_attr, _done = \
        GOODS[resource]
    Model = _model(label)
    with transaction.atomic():
        obj = Model.objects.select_for_update().filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if obj is None:
            raise E.ApiError(404, "not_found", "Record not found.")
        if receiver_attr and getattr(obj, receiver_attr) != user.pk:
            raise E.ApiError(403, "wrong_receiver",
                             "Only the receiver can reverse this handover.")
        if resource == "warehouse-deliveries" and role != "gm":
            raise E.ApiError(403, "forbidden_role",
                             "Only the General Manager reverses warehouse "
                             "deliveries.")
        if obj.status not in ("accepted", "received", "partial",
                              SHORTAGE_CLOSED_STATUS):
            raise E.ApiError(409, "invalid_transition",
                             f"This handover is {obj.status}; only an "
                             "accepted handover can be reversed.",
                             {"current_status": [obj.status]})
        qty = int(getattr(obj, recv_f) or 0)
        if qty:
            move_reversed(resource, obj, qty)  # refuses if used onward
        obj.status = "rejected" if resource == "production-handovers" \
            else "returned"
        if hasattr(obj, "reason"):
            obj.reason = reason[:300]
        if hasattr(obj, "rejection_reason"):
            obj.rejection_reason = reason[:300]
        if hasattr(obj, "returned_by_id"):
            obj.returned_by_id = user.pk
        if hasattr(obj, "returned_at"):
            obj.returned_at = timezone.now()
        history = list(getattr(obj, "edit_history", []) or [])
        history.append({"action": "reverse_acceptance", "qty": qty,
                        "reason": reason, "by": user.pk,
                        "by_name": getattr(user, "full_name", "") or "",
                        "at": timezone.now().isoformat()})
        obj.edit_history = history
        obj.version = int(getattr(obj, "version", 1) or 1) + 1
        obj.save()
    sender = _user(getattr(obj, sender_attr, None))
    _notify("handover_returned", actor=user, sender=sender, receiver=sender,
            extra_users=(sender,) if sender else (),
            reference=f"api:{resource}:{obj.pk}",
            dedupe_suffix="reverse_acceptance",
            payload={"resource": resource, "record_id": obj.pk,
                     "reason": reason, "action": "reverse_acceptance"})
    return obj


def _reverse_money(pid, reason, user):
    Handover = _model("commerce.MoneyHandover")
    Correction = _model("commerce.MoneyCorrectionRequest")
    with transaction.atomic():
        obj = Handover.objects.select_for_update().filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if obj is None:
            raise E.ApiError(404, "not_found", "Record not found.")
        if obj.recipient_id != user.pk:
            raise E.ApiError(403, "wrong_receiver",
                             "Only the receiver can reverse this handover.")
        if obj.status not in ("confirmed", "review"):
            raise E.ApiError(409, "invalid_transition",
                             f"This handover is {obj.status}; only an "
                             "accepted handover can be reversed.",
                             {"current_status": [obj.status]})
        # Void each receipt through the approved-correction mechanism:
        # history is retained, balances return to the sender.
        for receipt in obj.receipts.all():
            if Correction.objects.filter(
                    receipt=receipt, status="approved").exists():
                continue
            Correction.objects.create(
                handover=obj, receipt=receipt, reason=reason[:500],
                requested_by_id=user.pk, status="approved",
                decided_by_id=user.pk, decided_at=timezone.now(),
                decision_note="Receiver reversed acceptance and rejected.")
        obj.status = "returned"
        obj.reason = reason[:500]
        obj.decided_by_id = user.pk
        obj.decided_at = timezone.now()
        history = list(obj.edit_history or [])
        history.append({"action": "reverse_acceptance", "reason": reason,
                        "by": user.pk,
                        "by_name": getattr(user, "full_name", "") or "",
                        "at": timezone.now().isoformat()})
        obj.edit_history = history
        obj.version = int(obj.version or 1) + 1
        obj.save(update_fields=["status", "reason", "decided_by",
                                "decided_at", "edit_history", "version"])
    sender = _user(obj.sender_id)
    _notify("handover_returned", actor=user, sender=sender, receiver=sender,
            extra_users=(sender,) if sender else (),
            reference=f"api:money-handovers:{obj.pk}",
            dedupe_suffix="reverse_acceptance",
            payload={"resource": "money-handovers", "record_id": obj.pk,
                     "reason": reason, "action": "reverse_acceptance"})
    return obj


# ------------------------------------------------ pre-acceptance edit ----
_EDIT_FIELDS = {
    "production-handovers": ("bags", "material", "date", "weight_kg"),
    "finished-handovers": ("packs", "material", "date", "pack_size_kg"),
    "sales-handovers": ("packs", "material", "date", "pack_size_kg"),
    "direct-sales-issues": ("packs", "material", "date", "pack_size_kg"),
    "warehouse-deliveries": ("quantity", "material_type", "date",
                             "warehouse_name", "state", "driver_name",
                             "driver_phone", "supply_to",
                             "supply_to_phone", "notes"),
    "money-handovers": ("amount", "date", "method", "reference", "note",
                        "source"),
    "bran-collections": ("bags", "material", "customer_name",
                         "customer_phone", "note"),
}
_QTY_FIELD = {"production-handovers": "bags", "finished-handovers": "packs",
              "sales-handovers": "packs", "direct-sales-issues": "packs",
              "warehouse-deliveries": "quantity", "bran-collections": "bags"}


def _available_for(resource, obj, user, material):
    from . import stage2
    size = _size_of(obj)
    if resource == "production-handovers":
        return stage2.available_clean_bags(material)
    if resource == "finished-handovers":
        return stage2.production_packs(obj.sent_by_id, material, size)
    if resource in ("sales-handovers", "direct-sales-issues",
                    "warehouse-deliveries"):
        return stage2.finished_packs(material, size)
    if resource == "bran-collections":
        return stage2.bran_available(material)
    return 0


def edit_pending(resource, pid, data, user, role):
    """Sender edits directly before acceptance (Sarah item 25).
    Receiver sees the latest figure; version + audit history kept;
    the new quantity can never exceed sender Available."""
    if resource == "bran-collections":
        from .models import BranCollection
        Model, sender_attr = BranCollection, "recorded_by_id"
        open_statuses = ("pending_gm", "partial")
    elif resource == "money-handovers":
        Model = _model("commerce.MoneyHandover")
        sender_attr, open_statuses = "sender_id", ("pending",)
    elif resource in GOODS:
        Model = _model(GOODS[resource][0])
        sender_attr, open_statuses = GOODS[resource][4], OPEN_STATUSES
    else:
        raise E.ApiError(422, "validation_failed",
                         "This record cannot be edited here.",
                         {"resource": ["Not editable."]})
    # App edit payload: figure field + correct_figure{field,value} +
    # proposed_fields{...} + optional reason. Merge aliases, then
    # whitelist-check the merged result exactly as before.
    fields_in = {}
    for _src in ("proposed_fields", "proposed", "fields"):
        if isinstance(data.get(_src), dict):
            fields_in.update({k: v for k, v in data[_src].items()
                              if k not in ("correct_figure", "value")})
    _cf = data.get("correct_figure")
    if isinstance(_cf, dict) and _cf.get("field") not in (None, "") \
            and _cf.get("value") not in (None, ""):
        fields_in[str(_cf["field"])] = _cf["value"]
    for _k, _v in data.items():
        if _k not in ("fields", "proposed_fields", "proposed",
                      "correct_figure", "version", "if_match",
                      "reason"):
            fields_in[_k] = _v
    if data.get("reason") not in (None, "") \
            and "note" in _EDIT_FIELDS[resource] \
            and "note" not in fields_in:
        fields_in["note"] = str(data["reason"])[:500]
    if fields_in.get("source") == "sales_manager":
        fields_in["source"] = "sales_manager_money"
    allowed = _EDIT_FIELDS[resource]
    bad = [k for k in fields_in if k not in allowed]
    if bad or not fields_in:
        raise E.ApiError(422, "validation_failed",
                         "That part of the record cannot be edited.",
                         {k: ["Not editable."] for k in bad}
                         or {"fields": ["Say what to change."]})
    with transaction.atomic():
        obj = Model.objects.select_for_update().filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if obj is None:
            raise E.ApiError(404, "not_found", "Record not found.")
        if getattr(obj, sender_attr) != user.pk:
            raise E.ApiError(403, "wrong_sender",
                             "Only the sender can edit this before "
                             "acceptance.")
        if obj.status not in open_statuses:
            raise E.ApiError(
                409, "invalid_transition",
                "This record has been accepted. Ask for a correction "
                "through the MD instead.",
                {"current_status": [obj.status]})
        supplied_version = data.get("version", data.get("if_match"))
        if supplied_version not in (None, "") and int(supplied_version) \
                != int(getattr(obj, "version", 1) or 1):
            raise E.ApiError(409, "version_conflict",
                             "This record changed since you opened it. "
                             "Reload and try again.",
                             {"version": [str(obj.version)]})
        old = {k: (str(getattr(obj, k)) if getattr(obj, k) is not None
                   else None) for k in fields_in}
        mat_field = "material_type" if resource == "warehouse-deliveries" \
            else "material"
        new_material = str(fields_in.get(mat_field)
                           or getattr(obj, mat_field, "") or "").lower()
        if resource != "money-handovers" and new_material not in (
                "wheat", "maize"):
            raise E.ApiError(422, "validation_failed", "Check the fields.",
                             {"material": ["Choose wheat or maize."]})
        if resource == "money-handovers":
            received = obj.receipts.exclude(
                corrections__status="approved").aggregate(
                n=Sum("amount"))["n"] or Decimal("0")
            if received > 0:
                raise E.ApiError(
                    409, "invalid_transition",
                    "Part of this money has been accepted. Ask for a "
                    "correction through the MD instead.")
            if "amount" in fields_in:
                new_amount = money_qty(fields_in["amount"], "amount")
                if new_amount <= 0:
                    raise E.ApiError(422, "validation_failed",
                                     "Check the fields.",
                                     {"amount": ["Enter the amount."]})
                from .stage2 import money_available, insufficient
                source = str(fields_in.get("source")
                             or getattr(obj, "source", "") or "")
                # Available excludes this handover's own reservation
                # only via the pending remainder; add it back.
                avail = money_available(user, role, source or None) \
                    + Decimal(str(obj.amount))
                if new_amount > avail:
                    raise insufficient(avail, new_amount, "company money")
                fields_in["amount"] = new_amount
            if "source" in fields_in and fields_in["source"] not in (
                    "direct_sales", "sales_manager_money", "bran_money"):
                raise E.ApiError(422, "validation_failed",
                                 "Check the fields.",
                                 {"source": ["Choose direct_sales or "
                                             "sales_manager_money."]})
        else:
            qty_field = _QTY_FIELD[resource]
            received = int(getattr(
                obj, {"production-handovers": "received_bags",
                      "finished-handovers": "received_packs",
                      "sales-handovers": "received_packs",
                      "direct-sales-issues": "received_packs",
                      "warehouse-deliveries": "received_quantity",
                      "bran-collections": "confirmed_bags"}[resource],
                0) or 0)
            floor = received + int(getattr(obj, "shortage_qty", 0) or 0)
            old_qty = int(getattr(obj, qty_field))
            new_qty = whole_qty(fields_in.get(qty_field, old_qty),
                                qty_field)
            if new_qty <= 0 or new_qty < floor:
                raise E.ApiError(
                    422, "validation_failed", "Check the fields.",
                    {qty_field: [f"Enter at least {max(floor, 1)} "
                                 "(already accepted)."]})
            fields_in[qty_field] = new_qty
            old_material = getattr(obj, mat_field)
            avail = _available_for(resource, obj, user, new_material)
            # This handover's own pending remainder is already reserved
            # out of Available when the material is unchanged.
            own_reserved = (old_qty - floor) \
                if new_material == old_material else 0
            if new_qty - floor > avail + own_reserved:
                from .stage2 import insufficient
                raise insufficient(avail + own_reserved + floor, new_qty,
                                   f"{new_material} stock")
        for k, v in fields_in.items():
            setattr(obj, k, v)
        history = list(getattr(obj, "edit_history", []) or [])
        history.append({
            "action": "pre_acceptance_edit", "old_values": old,
            "new_values": {k: str(v) for k, v in fields_in.items()},
            "by": user.pk, "by_name": getattr(user, "full_name", "") or "",
            "at": timezone.now().isoformat()})
        obj.edit_history = history
        obj.version = int(getattr(obj, "version", 1) or 1) + 1
        if resource == "money-handovers":
            obj.save(update_fields=list(fields_in) + ["edit_history",
                                                      "version"])
        else:
            obj.save()
    receiver = _user(getattr(obj, "recipient_id", None))
    _notify("handover_edited", actor=user, sender=user, receiver=receiver,
            extra_users=(receiver,) if receiver else (),
            extra_roles=("gm",) if resource in (
                "bran-collections", "warehouse-deliveries") else (),
            reference=f"api:{resource}:{obj.pk}",
            dedupe_suffix=f"edit:v{obj.version}",
            payload={"resource": resource, "record_id": obj.pk,
                     "action": "pre_acceptance_edit",
                     "version": obj.version})
    try:
        AuditLog = _model("audit.AuditLog")
        AuditLog.objects.create(
            user_id=user.pk,
            user_name=getattr(user, "full_name", "") or "",
            user_role=role or "", module="api_v1",
            action="pre_acceptance_edit", object_type=resource,
            object_id=str(obj.pk),
            description=f"Sender edited pending {resource} #{obj.pk} "
                        f"{old} -> {fields_in}")
    except Exception:
        _log.exception("edit audit failed")
    return obj


# ------------------------------------------------ shortage MD decision ----
# Sarah 2026-12-29c item 3: a shortage no longer closes the record.
# It waits for the MD ("Shortage: waiting for MD"); the MD either
# closes it ("OK, close" -> "Closed with shortage") or sends it back
# for correction, which reopens it for the responsible staff with the
# shortage cleared (stock credited back) so it can be re-recorded.
SHORTAGE_RESOURCES = {
    "cleaning-jobs": "bag_stock.CleaningJob",
    "production-handovers": "bag_stock.ProductionTransfer",
    "finished-handovers": "bag_stock.FinishedHandover",
    "sales-handovers": "bag_stock.SalesGoodsHandover",
    "direct-sales-issues": "bag_stock.SalesGoodsHandover",
    "warehouse-deliveries": "finished_store.WarehouseDelivery",
    "bran-collections": "api_v1.BranCollection",
    "bran/collections": "api_v1.BranCollection",
    "team-results": "sales.SalesResult",
    "team-sales": "sales.SalesResult",
    "sales-results": "sales.SalesResult",
}


def record_shortage(obj, user, qty, reason=""):
    """Stamp a shortage and park the record waiting for the MD."""
    obj.shortage_qty = int(obj.shortage_qty or 0) + int(qty)
    obj.shortage_reason = str(reason or "")[:500]
    obj.shortage_by_id = user.pk
    obj.shortage_by_name = getattr(user, "full_name", "") or ""
    obj.shortage_at = timezone.now()
    obj.shortage_md_decision = ""
    obj.shortage_md_decided_by_id = None
    obj.shortage_md_decided_by_name = ""
    obj.shortage_md_decided_at = None
    obj.shortage_md_decision_note = ""
    obj.status = SHORTAGE_STATUS
    return obj


def _credit_shortage_back(resource, obj, qty):
    """Undo move_shortage: the missing quantity is outstanding again,
    back in the sender's custody (Available/Pending as before)."""
    mat, size = _material_of(obj), _size_of(obj)
    if resource == "cleaning-jobs":
        credit("bag_stock.BagPosition", "bags", qty,
               material=mat, location="cleaning")
    elif resource == "production-handovers":
        credit("bag_stock.BagPosition", "bags", qty,
               material=mat, location="clean_store")
    elif resource == "finished-handovers":
        credit("bag_stock.FinishedProductionStock", "packs", qty,
               officer_id=obj.sent_by_id, material=mat,
               pack_size_kg=size)
    elif resource in ("sales-handovers", "direct-sales-issues",
                      "warehouse-deliveries"):
        credit("bag_stock.FinishedStoreStock", "packs", qty,
               material=mat, pack_size_kg=size)
    # bran-collections: balance is derived; clearing shortage_qty
    # restores it, nothing to credit.


def _reopened_status(resource, obj):
    if resource == "cleaning-jobs":
        return "in_progress"
    if resource == "bran-collections":
        return "partial" if (obj.confirmed_bags or 0) > 0 else "pending_gm"
    if resource in ("team-results", "team-sales", "sales-results"):
        return "recorded"
    received = int(getattr(obj, "received_packs", 0)
                   or getattr(obj, "received_bags", 0)
                   or getattr(obj, "received_quantity", 0) or 0)
    if getattr(obj, "return_confirmed_qty", None):
        return "returned"
    return "partial" if received > 0 else "pending"


def shortage_decision(resource, pid, data, user, role):
    """MD decision on a shortage_waiting_md record. Returns the object.

    decision: "close" (aliases ok/ok_close/approve/closed) or
    "return" (aliases send_back/correction/reopen), note/reason
    required when sending back.
    """
    if role != "md":
        raise E.ApiError(403, "forbidden_role",
                         "Only the Managing Director decides shortages.")
    label = SHORTAGE_RESOURCES.get(resource)
    if label is None:
        raise E.ApiError(422, "validation_failed",
                         "This record cannot carry a shortage decision.",
                         {"resource": ["Unknown shortage record."]})
    raw = str(data.get("decision") or data.get("action")
              or data.get("outcome") or "").strip().lower()
    raw = raw.replace("-", "_").replace(" ", "_")
    if raw in ("close", "ok", "ok_close", "approve", "approved",
               "closed", "close_with_shortage", "confirm"):
        decision = "close"
    elif raw in ("return", "send_back", "correction", "reopen",
                 "return_for_correction", "send_back_for_correction",
                 "reject"):
        decision = "return"
    else:
        raise E.ApiError(
            422, "validation_failed", "Choose what to do with the shortage.",
            {"decision": ["Use close (OK, close) or return "
                          "(send back for correction)."]})
    note = str(data.get("note") or data.get("reason")
               or data.get("decision_note") or "").strip()
    if decision == "return" and not note:
        raise E.ApiError(422, "reason_required",
                         "Write what must be corrected.",
                         {"note": ["Write what must be corrected."]})
    Model = _model(label)
    with transaction.atomic():
        obj = Model.objects.select_for_update().filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if obj is None:
            raise E.ApiError(404, "not_found", "Record not found.")
        if obj.status == SHORTAGE_CLOSED_STATUS and decision == "close":
            return obj  # idempotent
        if obj.status != SHORTAGE_STATUS:
            raise E.ApiError(
                409, "invalid_transition",
                f"This record is {obj.status}, not waiting for the MD "
                "on a shortage.",
                {"current_status": [obj.status]})
        shortage_qty = int(obj.shortage_qty or 0)
        history = list(getattr(obj, "edit_history", []) or [])
        history.append({
            "action": "shortage_md_decision", "decision": decision,
            "shortage_qty": shortage_qty,
            "shortage_reason": obj.shortage_reason,
            "shortage_by_id": obj.shortage_by_id,
            "shortage_by_name": obj.shortage_by_name,
            "note": note, "by": user.pk,
            "by_name": getattr(user, "full_name", "") or "",
            "at": timezone.now().isoformat()})
        if hasattr(obj, "edit_history"):
            obj.edit_history = history
        obj.shortage_md_decision = ("closed" if decision == "close"
                                    else "returned")
        obj.shortage_md_decided_by_id = user.pk
        obj.shortage_md_decided_by_name = \
            getattr(user, "full_name", "") or ""
        obj.shortage_md_decided_at = timezone.now()
        obj.shortage_md_decision_note = note[:500]
        if decision == "close":
            obj.status = SHORTAGE_CLOSED_STATUS
        else:
            _credit_shortage_back(resource, obj, shortage_qty)
            obj.status = _reopened_status(resource, obj)
            if obj.status == "returned":
                obj.return_confirmed_qty = None
                obj.return_confirmed_by_id = None
                obj.return_confirmed_at = None
            # Shortage cleared: responsible staff correct the record
            # and may record a shortage again.
            obj.shortage_qty = 0
            obj.shortage_reason = ""
            obj.shortage_by_id = None
            obj.shortage_by_name = ""
            obj.shortage_at = None
            if resource == "cleaning-jobs":
                obj.counts_differ = True
        if hasattr(obj, "version"):
            obj.version = int(getattr(obj, "version", 1) or 1) + 1
        obj.save()
    responsible = _user(getattr(obj, "shortage_by_id", None)) or _user(
        getattr(obj, "sent_by_id", None)
        or getattr(obj, "issued_by_id", None)
        or getattr(obj, "recorded_by_id", None))
    # After a send-back shortage_by was cleared; history kept the name.
    if responsible is None and history:
        responsible = _user(history[-1].get("shortage_by_id"))
    sender = _user(getattr(obj, "sent_by_id", None)
                   or getattr(obj, "issued_by_id", None)
                   or getattr(obj, "recorded_by_id", None))
    receiver = _user(getattr(obj, "recipient_id", None))
    _notify("shortage_decided", actor=user, sender=sender,
            receiver=responsible or receiver,
            extra_users=tuple(x for x in (responsible, sender, receiver)
                              if x),
            reference=f"api:{resource}:{obj.pk}",
            dedupe_suffix=(f"shortage_decided:{decision}:"
                           f"{obj.shortage_md_decided_at.isoformat()}"),
            payload={"resource": resource, "record_id": obj.pk,
                     "decision": decision, "status": obj.status,
                     "material": _material_of(obj),
                     "shortage_qty": shortage_qty, "note": note})
    return obj
