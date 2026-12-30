"""Sales-manager team members, member goods in hand and team sales.

Owner rules (2026-12-27, tasks 3-6):
- The SM picker returns every registered team member (promoter/driver
  named entities, ``sales.SalesPerson``), whoever registered them, with
  the goods each member still holds per material. Registration accepts
  the app's name/channel aliases so a member is never lost to a field
  spelling (the empty-picker cause: creates with ``full_name`` or a
  non-model channel were refused, and members registered by a previous
  SM were not the current SM's rows to filter by).
- A team sale is recorded against a member's goods in hand
  (distributions given - results sold/returned). Sold packs were
  already debited from the SM when given to the member, so they are
  never debited twice; returned packs are credited back to the SM.
- Promoters/drivers use the sales-manager price and the sales-team
  commission rate. There is no separate promoter/driver price or
  commission anywhere in this flow; client price/commission figures
  are ignored and stamped server-side.
- Money: gross = sold x SM price; commission is retained at sale;
  expected company money (company due) = gross - commission and
  accumulates into the SM's sales balance (``money_in_hand`` via
  ``SalesResult.net_due_to_company``). "Full" payment means the member
  handed over the full expected company amount; "partial" is a smaller
  amount received, the rest stays outstanding against the member.
"""
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.apps import apps
from django.utils import timezone
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse

MATERIALS = ("wheat", "maize")
CENT = Decimal("0.01")


def err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message,
                         "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}
    body.update(extra)
    return JsonResponse(body, status=status)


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


def num(value):
    d = dec(value, Decimal("0"))
    return int(d) if d == d.to_integral_value() else float(d)


def money_str(value):
    return format(dec(value, Decimal("0")).quantize(CENT), "f")


def _notify(event, **kw):
    try:
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        return None


# ------------------------------------------------------------ pricing ----
def sm_price(material, on=None):
    """MD-set sales-manager pack price (10kg); None when not set.

    Promoter/driver/team channel spellings all resolve to the
    sales-manager price -- there is no separate team price.
    """
    PriceConfig = _model("pricing.PriceConfig")
    # A future-dated price is not effective early, anywhere.
    return PriceConfig.get_active_price(
        "sales_manager", material, "10kg", on or date.today())


def sm_commission_pct(material, on=None, sales_manager_id=None):
    """One commission % per Sales Manager, shared with his team."""
    from .contract_b import commission_pct_for
    return commission_pct_for(sales_manager_id, material, on or date.today())


def price_not_set(material):
    return err(422, "sales_manager_price_not_set",
               "The MD has not set the sales manager price for this "
               "material yet. Ask the MD to set the sales manager price.",
               {"unit_price": ["Sales manager price not set by MD."],
                "material": [material]})


# --------------------------------------------------------- member goods ----
def _result_equiv(qs):
    """Sold+returned pack equivalents (10kg packs + 1kg pieces/10)."""
    agg = qs.aggregate(sold=Sum("qty_sold"), pieces=Sum("qty_pieces_sold"),
                       returned=Sum("qty_returned"),
                       shortage=Sum("shortage_qty"),
                       pieces_ret=Sum("qty_pieces_returned"))
    return (Decimal(agg["sold"] or 0) + Decimal(agg["returned"] or 0)
            + Decimal(agg["shortage"] or 0)
            + Decimal(agg["pieces"] or 0) / 10
            + Decimal(agg["pieces_ret"] or 0) / 10)


def distribution_remaining(distribution):
    """Packs of one distribution still with the member.

    Linked results consume their own distribution; results recorded
    without a distribution (website flow) consume the member's oldest
    distributions first, so the total never double-counts.
    """
    Result = _model("sales.SalesResult")
    linked = _result_equiv(Result.objects.filter(
        distribution_id=distribution.pk, is_corrected=False))
    remaining = Decimal(distribution.qty_given) - linked
    if remaining <= 0:
        return Decimal("0")
    # Unlinked results for this member/material eat oldest first.
    unlinked = _result_equiv(Result.objects.filter(
        sales_person_id=distribution.sales_person_id,
        material_type=distribution.material_type,
        distribution__isnull=True, is_corrected=False))
    if unlinked <= 0:
        return remaining
    Distribution = _model("sales.SalesDistributionRecord")
    older = Distribution.objects.filter(
        sales_person_id=distribution.sales_person_id,
        material_type=distribution.material_type,
        pk__lt=distribution.pk).order_by("pk")
    for dist in older:
        older_linked = _result_equiv(Result.objects.filter(
            distribution_id=dist.pk, is_corrected=False))
        older_remaining = max(Decimal("0"),
                              Decimal(dist.qty_given) - older_linked)
        eaten = min(older_remaining, unlinked)
        unlinked -= eaten
        if unlinked <= 0:
            break
    return max(Decimal("0"), remaining - unlinked)


def member_goods(person_id):
    """Goods in hand per material for one member (packs, may be .1s)."""
    Distribution = _model("sales.SalesDistributionRecord")
    goods = {m: Decimal("0") for m in MATERIALS}
    for dist in Distribution.objects.filter(
            sales_person_id=person_id).order_by("pk"):
        if dist.material_type in goods:
            goods[dist.material_type] += distribution_remaining(dist)
    return goods


def all_team_goods():
    from .request_cache import memo as _memo
    return _memo(("all_team_goods",), lambda: _all_team_goods_impl())


def _all_team_goods_impl():
    """Goods in hand with the whole team, per material."""
    Distribution = _model("sales.SalesDistributionRecord")
    goods = {m: Decimal("0") for m in MATERIALS}
    for dist in Distribution.objects.all().order_by("pk"):
        if dist.material_type in goods:
            goods[dist.material_type] += distribution_remaining(dist)
    return goods


def member_out(person):
    goods = member_goods(person.pk)
    goods_out = {m: num(goods[m]) for m in MATERIALS}
    goods_out["total"] = num(sum(goods.values()))
    return {
        "id": person.pk, "member_id": person.pk,
        "name": person.name, "full_name": person.name,
        "phone": person.phone or "",
        "channel": person.channel, "type": person.channel,
        "member_type": person.channel,
        "channel_label": (person.channel or "").title(),
        "status": (person.status or "active").lower(),
        "status_label": (person.status or "active").title(),
        "viewer_status": (person.status or "active").lower(),
        "notes": person.notes or "",
        "created_by": person.created_by_id,
        "created_at": person.created_at.isoformat()
        if person.created_at else None,
        "goods_in_hand": goods_out,
        "goods_by_material": dict(goods_out),
        "packs_in_hand": dict(goods_out),
        "wheat_in_hand": goods_out["wheat"],
        "maize_in_hand": goods_out["maize"],
        "goods_wheat": goods_out["wheat"],
        "goods_maize": goods_out["maize"],
        "packs_out": goods_out["total"],
        "packs_held": goods_out["total"],
        "holds_now": goods_out["total"],
        "balance": goods_out["total"],
    }


def _member_from_data(data):
    raw = None
    for key in ("team_member_id", "member_id", "sales_person_id",
                "salesperson_id", "person_id", "team_member", "member",
                "sales_person", "salesperson"):
        value = data.get(key)
        if isinstance(value, dict):
            value = value.get("id")
        if value not in (None, ""):
            raw = value
            break
    if raw is None or not str(raw).isdigit():
        return None, raw
    person = _model("sales.SalesPerson").objects.filter(pk=int(raw)).first()
    return person, raw


# ------------------------------------------------------------- handlers ----
def team_members(request, ep, user, role, params, data):
    """GET list (picker) / POST register / GET detail / PATCH, with goods."""
    SalesPerson = _model("sales.SalesPerson")
    method, path = ep["method"], ep["path"]
    pid = params.get("id")

    if path == "/api/v1/team-members/" and method == "GET":
        # Every registered member, whoever registered them: the picker
        # must not come back empty because a previous SM (or the MD/GM
        # oversight) created the rows. ?status=active filters if asked.
        qs = SalesPerson.objects.all().order_by("name", "pk")
        status = str(request.GET.get("status") or "").strip().lower()
        items = [member_out(p) for p in qs[:500]]
        if status:
            items = [i for i in items if i["status"] == status]
        return ok(items, count=len(items), next_cursor=None, limit=len(items))

    if path == "/api/v1/team-members/" and method == "POST":
        if role != "sales_manager":
            return err(403, "forbidden_role",
                       "Only the sales manager registers team members.")
        name = str(data.get("name") or data.get("full_name")
                   or data.get("member_name") or "").strip()
        if not name:
            return err(422, "validation_failed", "Enter the member's name.",
                       {"name": ["Enter the name."]})
        channel = str(data.get("channel") or data.get("type")
                      or data.get("member_type")
                      or data.get("sales_user_type") or "").strip().lower()
        if channel not in ("promoter", "driver"):
            return err(422, "validation_failed",
                       "Choose whether this member is a promoter or a driver.",
                       {"channel": ["Choose promoter or driver."]})
        phone = str(data.get("phone") or data.get("phone_number")
                    or "").strip()
        existing = SalesPerson.objects.filter(name__iexact=name).first()
        if existing is not None:
            if phone and not existing.phone:
                existing.phone = phone
                existing.save(update_fields=["phone"])
            return ok(member_out(existing), 200)
        person = SalesPerson.objects.create(
            name=name, channel=channel, phone=phone, status="active",
            notes=str(data.get("notes") or data.get("note") or "")[:500],
            created_by_id=user.pk)
        try:
            _notify("team_event", actor=user, sender=user, receiver=None,
                extra_roles=("gm",),
                reference=f"api:team-members:{person.pk}",
                dedupe_suffix="recorded",
                payload={"resource": "team-members",
                         "record_id": person.pk})
        except Exception:
            pass
        return ok(member_out(person), 201)

    person = SalesPerson.objects.filter(pk=pid).first() \
        if str(pid or "").isdigit() else None
    if person is None:
        return err(404, "not_found", "Team member not found.")
    if method == "GET":
        # Detail and /goods/ both carry goods in hand per material.
        out = member_out(person)
        if path.endswith("/ledger/"):
            from .aggregates import team_ledger
            out["figures"] = team_ledger(person.pk)
            out.update(out["figures"])
        return ok(out)
    if method == "PATCH":
        if role != "sales_manager":
            return err(403, "forbidden_role",
                       "Only the sales manager edits team members.")
        if data.get("name") or data.get("full_name"):
            person.name = str(data.get("name")
                              or data.get("full_name")).strip()
        channel = str(data.get("channel") or data.get("type")
                      or "").strip().lower()
        if channel and channel not in ("promoter", "driver"):
            return err(422, "validation_failed",
                       "Choose whether this member is a promoter or a driver.",
                       {"channel": ["Choose promoter or driver."]})
        if channel in ("promoter", "driver"):
            person.channel = channel
        if data.get("phone") is not None or data.get("phone_number"):
            person.phone = str(data.get("phone")
                               or data.get("phone_number") or "").strip()
        if data.get("status"):
            person.status = str(data["status"]).strip().lower()
        if data.get("notes") is not None or data.get("note") is not None:
            person.notes = str(data.get("notes")
                               or data.get("note") or "")[:500]
        person.save()
        return ok(member_out(person))
    return err(405, "method_not_allowed", "This cannot be done here.")


def _int_qty(data, names, field, fields):
    raw = next((data[n] for n in names if data.get(n) not in (None, "")),
               None)
    if raw is None:
        return 0
    try:
        value = Decimal(str(raw))
        if value != value.to_integral_value() or value < 0:
            raise ValueError
        return int(value)
    except (InvalidOperation, ValueError, TypeError):
        fields[field] = ["Enter a whole number of packs (zero or more)."]
        return 0


def _result_out(result):
    return {
        "id": result.pk, "sales_result_id": result.pk,
        "distribution_id": result.distribution_id,
        "team_member_id": result.sales_person_id,
        "member_id": result.sales_person_id,
        "material": result.material_type,
        "material_type": result.material_type,
        "qty_sold": result.qty_sold, "qty_returned": result.qty_returned,
        "unit_price": money_str(result.unit_price),
        "gross_amount": money_str(result.gross_value),
        "commission_pct": format(dec(result.commission_pct,
                                     Decimal("0")).normalize(), "f"),
        "commission_amount": money_str(result.commission_amount),
        "commission_retained": money_str(result.commission_amount),
        "expected_company_amount": money_str(result.net_due_to_company),
        "company_due": money_str(result.net_due_to_company),
        "amount_received": money_str(result.amount_returned),
        "amount_returned": money_str(result.amount_returned),
        "outstanding_amount": money_str(
            max(Decimal("0"), dec(result.net_due_to_company)
                - dec(result.amount_returned))),
        "date": result.date.isoformat() if result.date else None,
        "recorded_by": result.recorded_by_id,
        "material_label": (result.material_type or "").title(),
        "payment_status": ("full" if dec(result.amount_returned)
                           >= dec(result.net_due_to_company) else "partial"),
        "payment_status_label": ("Paid in full"
                                 if dec(result.amount_returned)
                                 >= dec(result.net_due_to_company)
                                 else "Part paid"),
        "status": getattr(result, "status", "recorded") or "recorded",
        "status_label": ("Shortage: waiting for MD"
                         if getattr(result, "status", "") == "shortage_waiting_md"
                         else "Closed with shortage"
                         if getattr(result, "status", "") == "closed_with_shortage"
                         else "Recorded"),
        "shortage_qty": getattr(result, "shortage_qty", 0) or 0,
        "viewer_status": getattr(result, "status", "recorded") or "recorded",
        "price_channel": "sales_manager",
        "commission_channel": "sales_team",
    }


def team_sales(request, ep, user, role, params, data):
    """POST /team-sales/ record a member sale; GET list / member goods."""
    method, path = ep["method"], ep["path"]
    if method == "GET" and path == "/api/v1/team-sales/member-goods/":
        raw = (request.GET.get("member_id")
               or request.GET.get("team_member_id")
               or request.GET.get("sales_person_id"))
        person = _model("sales.SalesPerson").objects.filter(
            pk=raw).first() if str(raw or "").isdigit() else None
        if person is None:
            return err(404, "not_found", "Team member not found.",
                       {"member_id": ["Choose a team member."]})
        return ok(member_out(person))
    if method == "GET" and path == "/api/v1/team-sales/":
        Result = _model("sales.SalesResult")
        qs = Result.objects.filter(is_corrected=False).order_by("-pk")
        if role == "sales_manager":
            qs = qs.filter(recorded_by_id=user.pk)
        member_id = (request.GET.get("member_id")
                     or request.GET.get("team_member_id"))
        if str(member_id or "").isdigit():
            qs = qs.filter(sales_person_id=int(member_id))
        items = [_result_out(r) for r in qs[:200]]
        return ok(items, count=len(items), next_cursor=None,
                  limit=len(items))
    if method == "GET":  # /team-sales/{id}/
        Result = _model("sales.SalesResult")
        result = Result.objects.filter(pk=params.get("id")).first() \
            if str(params.get("id") or "").isdigit() else None
        if result is None:
            return err(404, "not_found", "Team sale not found.")
        if role == "sales_manager" and result.recorded_by_id != user.pk:
            return err(403, "forbidden_role", "This record is not yours.")
        out = _result_out(result)
        person = _model("sales.SalesPerson").objects.filter(
            pk=result.sales_person_id).first()
        if person is not None:
            out["member"] = member_out(person)
            out["goods_in_hand"] = out["member"]["goods_in_hand"]
        return ok(out)
    if method != "POST":
        return err(405, "method_not_allowed", "This cannot be done here.")
    if role != "sales_manager":
        return err(403, "forbidden_role",
                   "Only the sales manager records team sales.")

    person, _raw = _member_from_data(data)
    material = str(data.get("material") or data.get("material_type")
                   or "").strip().lower()
    fields = {}
    if person is None:
        fields["member_id"] = ["Choose a team member."]
    elif (person.status or "active").lower() in (
            "inactive", "suspended", "dismissed"):
        fields["member_id"] = ["This team member is not active."]
    if material not in MATERIALS:
        fields["material"] = ["Choose wheat or maize."]
    qty_sold = _int_qty(data, ("qty_sold", "sold_qty", "packs_sold",
                               "sold", "packs"), "qty_sold", fields)
    qty_returned = _int_qty(data, ("qty_returned", "returned_qty",
                                   "returns", "returned"),
                            "qty_returned", fields)
    qty_shortage = _int_qty(data, ("shortage_qty", "qty_shortage",
                                   "shortage_packs"),
                            "shortage_qty", fields)
    _shortage_confirmed = data.get("shortage_confirmed") is True or str(
        data.get("shortage_confirmed") or "").lower() in (
            "true", "1", "yes")
    if qty_shortage and not _shortage_confirmed:
        fields["shortage_confirmed"] = [
            "Confirm the shortage to close it waiting for MD."]
    if qty_shortage and str(data.get("entry_type") or "").lower() not in (
            "full", "final"):
        fields["entry_type"] = [
            "Shortage can only close a Full/Final entry."]
    if not fields and qty_sold + qty_returned + qty_shortage <= 0:
        fields["qty_sold"] = ["Enter packs sold or returned."]
    on_raw = data.get("date") or date.today().isoformat()
    try:
        on = date.fromisoformat(str(on_raw)[:10])
    except ValueError:
        fields["date"] = ["Enter a valid date."]
        on = date.today()
    if fields:
        return err(422, "validation_failed", "Check the fields.", fields)

    # Price + commission frozen from goods-given (distribution) time;
    # legacy distributions with no stamp fall back to today's SM
    # price / this manager's commission %.
    _fallback_price = sm_price(material, on) if qty_sold else Decimal("0")
    _fallback_pct = sm_commission_pct(material, on, user.pk)
    def _chunk_terms(dist):
        p = dec(getattr(dist, "unit_price", None), Decimal("0"))
        if not p or p <= 0:
            p = dec(_fallback_price, Decimal("0"))
        c = dec(getattr(dist, "commission_pct", None))
        if c is None or (c == 0 and not getattr(dist, "unit_price", None)):
            c = _fallback_pct
        return p.quantize(CENT), c
    _Distribution0 = _model("sales.SalesDistributionRecord")
    _dist_id0 = next((data[k] for k in (
        "distribution_id", "distribution", "record_id")
        if data.get(k) not in (None, "")), None)
    _dqs0 = _Distribution0.objects.filter(
        sales_person_id=person.pk, material_type=material)
    if str(_dist_id0 or "").isdigit():
        _dqs0 = _dqs0.filter(pk=int(_dist_id0))
    _sold_left = qty_sold
    gross = Decimal("0"); commission = Decimal("0")
    price = Decimal("0"); pct = _fallback_pct
    for _dist in _dqs0.order_by("pk"):
        if _sold_left <= 0:
            break
        _room = int(distribution_remaining(_dist))
        _take = min(_room, _sold_left)
        if _take <= 0:
            continue
        _p, _c = _chunk_terms(_dist)
        if not price:
            price, pct = _p, _c
        _g = (_p * _take).quantize(CENT, rounding=ROUND_HALF_UP)
        gross += _g
        commission += (_g * _c / Decimal("100")).quantize(
            CENT, rounding=ROUND_HALF_UP)
        _sold_left -= _take
    if qty_sold and _sold_left == qty_sold:
        # No goods held: held check inside the transaction reports it;
        # price the request at fallback for payment validation.
        if _fallback_price is None or dec(_fallback_price) <= 0:
            return price_not_set(material)
        price = dec(_fallback_price).quantize(CENT)
        gross = (price * qty_sold).quantize(CENT, rounding=ROUND_HALF_UP)
        commission = (gross * pct / Decimal("100")).quantize(
            CENT, rounding=ROUND_HALF_UP)
    elif qty_sold and price <= 0:
        return price_not_set(material)
    expected = gross - commission  # company due, accumulates to SM

    pay_status = str(data.get("payment_status")
                     or data.get("payment_type") or "").strip().lower()
    if pay_status in ("part", "partially_paid", "part_paid"):
        pay_status = "partial"
    amount_raw = next((data[n] for n in (
        "amount_received", "money_received", "amount_returned",
        "amount_paid", "paid") if data.get(n) not in (None, "")), None)
    amount = dec(amount_raw)
    if amount_raw is not None and (amount is None or amount < 0):
        return err(422, "validation_failed", "Check the fields.",
                   {"amount_received": ["Enter the money received."]})
    if pay_status == "full":
        # Full = the full expected company amount after commission.
        if amount is not None and amount.quantize(CENT) != expected:
            return err(422, "validation_failed",
                       "This is partial, not full.",
                       {"payment_status": ["This is partial, not full."]})
        received = expected
    elif pay_status == "partial":
        if amount is None:
            return err(422, "validation_failed", "Check the fields.",
                       {"amount_received": [
                           "Enter the money received for a partial "
                           "payment."]})
        received = amount.quantize(CENT)
    elif pay_status in ("", "none"):
        if amount is None:
            return err(422, "validation_failed", "Check the fields.",
                       {"payment_status": [
                           "Say whether payment is full or partial."]})
        received = amount.quantize(CENT)
        pay_status = "full" if received == expected else "partial"
    else:
        return err(422, "validation_failed", "Check the fields.",
                   {"payment_status": ["Choose full or partial."]})
    if received > expected:
        return err(422, "payment_exceeds_company_due",
                   "Money received cannot be more than the company "
                   "amount due after commission.",
                   {"amount_received": [
                       f"Company due is {money_str(expected)}."]})
    if pay_status == "partial" and received == expected:
        return err(422, "validation_failed", "This is full, not partial.",
                   {"payment_status": ["This is full, not partial."]})
    method_pay = str(data.get("payment_method") or data.get("method")
                     or "").strip().lower()
    if method_pay and method_pay not in ("cash", "transfer", "mixed"):
        return err(422, "validation_failed", "Check the fields.",
                   {"payment_method": ["Choose cash or transfer."]})
    note = str(data.get("note") or data.get("notes") or "")[:500]

    Distribution = _model("sales.SalesDistributionRecord")
    Result = _model("sales.SalesResult")
    Stock = _model("bag_stock.SalesManagerStock")
    with transaction.atomic():
        # Lock the member's distributions so two sales cannot spend the
        # same packs; goods in hand is the member's, not the SM's stock.
        # Locked holdings: a named distribution is the only source;
        # otherwise the member's holdings for this material (FIFO).
        _dist_id = next((data[k] for k in (
            "distribution_id", "distribution", "record_id")
            if data.get(k) not in (None, "")), None)
        _dqs = Distribution.objects.select_for_update().filter(
            sales_person_id=person.pk, material_type=material)
        if _dist_id is not None:
            if not str(_dist_id).isdigit():
                return err(422, "validation_failed", "Check the fields.",
                           {"distribution_id": ["Choose the distribution."]})
            _dqs = _dqs.filter(pk=int(_dist_id))
            if not _dqs.exists():
                return err(422, "validation_failed", "Check the fields.",
                           {"distribution_id": [
                               "That distribution is not this member's "
                               f"{material} goods."]})
        dists = list(_dqs.order_by("pk"))
        remaining = [(d, distribution_remaining(d)) for d in dists]
        held = sum((r for _d, r in remaining), Decimal("0"))
        if Decimal(qty_sold + qty_returned + qty_shortage) > held:
            return err(422, "insufficient_balance",
                       f"Not enough {material} packs with "
                       f"{person.name}: they hold {num(held)} and you "
                       f"asked for {qty_sold + qty_returned}. Give goods "
                       f"to the member first.",
                       {"held": [str(num(held))],
                        "requested": [str(qty_sold + qty_returned
                                          + qty_shortage)],
                        "available": [str(num(held))],
                        "goods_in_hand": [str(num(held))]})
        # FIFO across distributions: one result per distribution chunk,
        # sold first then returned, money split by chunk company due.
        chunks = []  # (distribution, sold, returned, shortage)
        sold_left, returned_left = qty_sold, qty_returned
        shortage_left = qty_shortage
        for dist, room in remaining:
            if sold_left + returned_left + shortage_left <= 0:
                break
            room_packs = int(room)
            take_sold = min(room_packs, sold_left)
            take_returned = min(room_packs - take_sold, returned_left)
            take_shortage = min(
                room_packs - take_sold - take_returned, shortage_left)
            if take_sold + take_returned + take_shortage:
                chunks.append([dist, take_sold, take_returned,
                               take_shortage])
                sold_left -= take_sold
                returned_left -= take_returned
                shortage_left -= take_shortage
        if sold_left + returned_left + shortage_left:
            # Held includes loose pieces; whole-pack sale cannot use them.
            return err(422, "insufficient_balance",
                       f"Not enough whole {material} packs with "
                       f"{person.name}.",
                       {"held": [str(num(held))],
                        "requested": [str(qty_sold + qty_returned
                                          + qty_shortage)]})
        results = []
        received_left = received
        for index, (dist, take_sold, take_returned, take_shortage) in enumerate(chunks):
            chunk_price, chunk_pct = _chunk_terms(dist)
            chunk_gross = chunk_price * take_sold
            chunk_expected = chunk_gross - (
                chunk_gross * chunk_pct / Decimal("100")).quantize(
                    CENT, rounding=ROUND_HALF_UP)
            if index == len(chunks) - 1:
                chunk_received = received_left
            elif expected > 0:
                chunk_received = (received * chunk_expected / expected
                                  ).quantize(CENT, rounding=ROUND_HALF_UP)
                chunk_received = min(chunk_received, received_left)
            else:
                chunk_received = Decimal("0")
            received_left -= chunk_received
            results.append(Result.objects.create(
                date=on, distribution=dist, sales_person=person,
                material_type=material, qty_sold=take_sold,
                qty_returned=take_returned,
                unit_price=chunk_price,
                unit_price_piece=chunk_price / 10,
                commission_pct=chunk_pct, amount_returned=chunk_received,
                recorded_by_id=user.pk, notes=note,
                shortage_qty=take_shortage,
                shortage_reason=str(data.get("shortage_reason")
                                    or data.get("reason") or "")[:500]
                if take_shortage else "",
                shortage_by_id=user.pk if take_shortage else None,
                shortage_by_name=(getattr(user, "full_name", "") or "")
                if take_shortage else "",
                shortage_at=timezone.now() if take_shortage else None,
                status="shortage_waiting_md" if take_shortage
                else "recorded"))
        if qty_returned:
            # Returned packs come back to the SM. Sold packs were
            # debited at distribution and are not debited again.
            row, _created = Stock.objects.select_for_update().get_or_create(
                officer_id=user.pk, material=material,
                pack_size_kg=Decimal("10"))
            row.packs += qty_returned
            row.save(update_fields=["packs"])
        sm_row = Stock.objects.filter(
            officer_id=user.pk, material=material,
            pack_size_kg=Decimal("10")).first()
        sm_packs = sm_row.packs if sm_row else 0

    from .custody import money_in_hand
    balance = money_in_hand(user, role)
    member_after = member_out(person)
    out = {
        "id": results[0].pk if results else None,
        "team_sale_id": results[0].pk if results else None,
        "sales_result_ids": [r.pk for r in results],
        "results": [_result_out(r) for r in results],
        "member": member_after,
        "team_member_id": person.pk, "member_id": person.pk,
        "member_name": person.name,
        "material": material, "material_type": material,
        "qty_sold": qty_sold, "qty_returned": qty_returned,
        "shortage_qty": qty_shortage,
        "goods_in_hand_before": num(held),
        "goods_in_hand": member_after["goods_in_hand"],
        "unit_price": money_str(price),
        "price_channel": "sales_manager",
        "gross_amount": money_str(gross), "total": money_str(gross),
        "commission_pct": format(pct.normalize(), "f"),
        "commission_amount": money_str(commission),
        "commission_retained": money_str(commission),
        "commission_channel": "sales_team",
        "expected_company_amount": money_str(expected),
        "company_due": money_str(expected),
        "amount_received": money_str(received),
        "amount_returned": money_str(received),
        "payment_status": pay_status,
        "payment_status_label": "Paid in full" if pay_status == "full" else "Part paid",
        "payment_type": pay_status,
        "material_label": material.title(),
        "status": ("shortage_waiting_md" if qty_shortage else "recorded"),
        "status_label": ("Shortage: waiting for MD" if qty_shortage
                         else "Recorded"),
        "viewer_status": "recorded",
        "payment_method": method_pay or None,
        "outstanding_amount": money_str(expected - received),
        "balance_owing": money_str(expected - received),
        "money_in_hand": money_str(balance),
        "sales_balance": money_str(balance),
        "sm_packs_in_hand": sm_packs,
        "date": on.isoformat(), "note": note,
    }
    # Generic receipt record (protected ApiRecord contract surface).
    try:
        ApiRecord = _model("api_v1.ApiRecord")
        rec = ApiRecord.objects.create(
            kind="team-sales",
            reference=f"TS-{results[0].pk}" if results else "TS-0",
            status="recorded",
            parent_id=str(person.pk),
            payload={k: v for k, v in out.items()
                     if k not in ("member", "results")},
            owner_id=user.pk, owner_role=role)
        out["record_id"] = rec.pk
        out["reference"] = rec.reference
    except Exception:
        pass
    try:
        from .target_rewards import check_target_hits
        check_target_hits(user.pk, on)
    except Exception:
        pass
    if qty_shortage:
        _notify("shortage_waiting_md", actor=user, sender=user,
                receiver=None, extra_roles=("md",),
                reference=f"api:team-results:{out['id']}",
                dedupe_suffix="shortage_waiting_md",
                payload={"resource": "team-results",
                         "record_id": out["id"], "material": material,
                         "shortage_qty": qty_shortage,
                         "status": "shortage_waiting_md",
                         "status_label": "Shortage: waiting for MD"})
    if qty_shortage:
        _notify("shortage_waiting_md", actor=user, sender=user,
                receiver=None, extra_roles=("md",),
                reference=f"api:team-results:{out['id']}",
                dedupe_suffix="shortage_waiting_md",
                payload={"resource": "team-results",
                         "record_id": out["id"], "material": material,
                         "shortage_qty": qty_shortage,
                         "status": "shortage_waiting_md",
                         "status_label": "Shortage: waiting for MD"})
    _notify("team_event", actor=user, sender=user, receiver=None,
            extra_roles=("gm",),
            reference=f"api:team-sales:{out['id']}",
            dedupe_suffix="recorded",
            payload={"resource": "team-sales", "record_id": out["id"],
                     "member_id": person.pk, "material": material})
    return ok(out, 201)


# ------------------------------------------------- money aggregates ----
def team_expected_total(sm_id=None, material=None):
    """Expected company money from team sales (non-corrected results)."""
    Result = _model("sales.SalesResult")
    qs = Result.objects.filter(is_corrected=False)
    if sm_id is not None:
        qs = qs.filter(recorded_by_id=sm_id)
    if material:
        qs = qs.filter(material_type=material)
    return qs.aggregate(n=Sum("net_due_to_company"))["n"] or Decimal("0")


def team_commission_total(sm_id):
    Result = _model("sales.SalesResult")
    return Result.objects.filter(
        recorded_by_id=sm_id, is_corrected=False).aggregate(
        n=Sum("commission_amount"))["n"] or Decimal("0")


def sold_money_by_material(sm_id):
    """Expected company money from goods sold, per material.

    Own reported sales + team sales. This is the gross sold figure;
    custody allocates money already accepted by the GM across it.
    """
    Sale = _model("commerce.ReportedSale")
    out = {}
    for mat in MATERIALS:
        own = Sale.objects.filter(recorded_by_id=sm_id, material=mat) \
            .aggregate(n=Sum("expected_company_amount"))["n"] \
            or Decimal("0")
        out[mat] = dec(own) + dec(team_expected_total(sm_id, mat))
    return out


def team_goods_for_sm(sm_id):
    from .request_cache import memo as _memo
    return _memo(("team_goods_for_sm", sm_id), lambda: _team_goods_for_sm_impl(sm_id))


def _team_goods_for_sm_impl(sm_id):
    """Team goods given out by THIS sales manager only, per material.

    (all_team_goods() is the whole factory's team packs -- correct for
    MD oversight, wrong on one SM's own balance.)"""
    Distribution = _model("sales.SalesDistributionRecord")
    goods = {m: Decimal("0") for m in MATERIALS}
    for dist in Distribution.objects.filter(
            recorded_by_id=sm_id).order_by("pk"):
        if dist.material_type in goods:
            goods[dist.material_type] += distribution_remaining(dist)
    return goods
