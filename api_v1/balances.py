"""One balance truth (Sarah corrections 2026-12-29, item 1 + 11-15).

Every endpoint that shows a balance reads it from here (directly, or via
the custody rows this module enriches), so custody/me, dashboards,
stock/*, the hero chain, bran and the SM/GM/MD figures cannot disagree.

Semantics, for every balance row:
    total     = everything in this person's / location's custody
    pending   = the part of total already sent onward and waiting for
                the receiver to accept (reserved; cannot be sent again)
    available = total - pending (what can still be sent/used/sold)
Sending moves Available -> Pending (total unchanged); the receiver is
credited only on accept; part-accept moves that part and the remainder
stays Pending; rejection frees the reservation back to Available.

Balances come from the custody tables (BagPosition, ProductionHolding,
PowderHolding, FinishedProductionStock, FinishedStoreStock,
SalesManagerStock, bran receipts-sales, money receipts) -- never from
movement sums, which diverge after corrections/opening balances.
Nothing is clamped to zero: if pending exceeds total (a data error),
available goes negative and a `variance` field says so, instead of the
error being hidden.
"""
from decimal import Decimal

from django.apps import apps
from django.db.models import Sum

MATERIALS = ("wheat", "maize")
OPEN_GOODS_STATUSES = ("pending", "partial", "disputed")
OPEN_MONEY_STATUSES = ("pending", "review")


def _model(label):
    return apps.get_model(label)


def dec(value, default=Decimal("0")):
    if value in (None, ""):
        return default
    try:
        out = Decimal(str(value))
    except Exception:
        return default
    return out if out.is_finite() else default


def num(value):
    d = dec(value)
    return int(d) if d == d.to_integral_value() else float(d)


def balance_row(key, label, material, unit, total, pending=0, incoming=0,
                pack_size_kg=None):
    """The one balance shape: {key,label,material,unit,available,
    pending,total} plus back-compat quantity/*_quantity aliases."""
    total_d, pending_d = dec(total), dec(pending)
    available = total_d - pending_d
    row = {
        "key": key, "label": label, "material": material, "unit": unit,
        "unit_label": "₦" if unit == "naira" else unit,
        "material_label": material.title() if material else None,
        "quantity": num(total_d),
        "total": num(total_d),
        "available": num(available),
        "pending": num(pending_d),
        "available_quantity": num(available),
        "pending_quantity": num(pending_d),
        "total_quantity": num(total_d),
        "incoming_pending": num(incoming),
        "incoming_pending_quantity": num(incoming),
        "unique_key": key if not material or key.endswith(f"_{material}")
        else f"{key}_{material}",
    }
    if available < 0:
        # Data error surfaced, never clamped away.
        row["variance"] = num(available)
        row["variance_note"] = (
            "Pending sent is more than the balance held. "
            "Ask the MD to check opening balances / corrections.")
    if pack_size_kg is not None:
        row["pack_size_kg"] = num(pack_size_kg)
    return row


# ------------------------------------------------------- pending sums ----
def _remainder_sum(qs, sent_field, received_field, returned_field=None,
                   shortage_field="shortage_qty"):
    total = 0
    for obj in qs:
        left = int(getattr(obj, sent_field) or 0) \
            - int(getattr(obj, received_field, 0) or 0) \
            - int(getattr(obj, shortage_field, 0) or 0)
        if returned_field:
            left -= int(getattr(obj, returned_field, 0) or 0)
        total += left  # not clamped: a negative remainder is a variance
    return total


def pending_clean_bags(material):
    Transfer = _model("bag_stock.ProductionTransfer")
    return _remainder_sum(
        Transfer.objects.filter(material=material,
                                status__in=OPEN_GOODS_STATUSES),
        "bags", "received_bags")


def pending_production_packs(officer_id, material, size):
    Handover = _model("bag_stock.FinishedHandover")
    return _remainder_sum(
        Handover.objects.filter(sent_by_id=officer_id, material=material,
                                pack_size_kg=size,
                                status__in=OPEN_GOODS_STATUSES),
        "packs", "received_packs", "returned_packs")


def pending_finished_packs(material, size=None):
    """Packs sent from the finished store, waiting acceptance.

    Sales handovers are per pack size; warehouse deliveries carry no
    pack-size split in this balance, so they are counted ONCE (when
    ``size`` is None or the 10 kg row), never once per size row --
    the old per-size sum double-counted warehouse Pending whenever
    more than one pack size was in stock (2026-12-30f)."""
    Sales = _model("bag_stock.SalesGoodsHandover")
    qs = Sales.objects.filter(material=material,
                              status__in=OPEN_GOODS_STATUSES)
    if size is not None:
        qs = qs.filter(pack_size_kg=size)
    pending = _remainder_sum(qs, "packs", "received_packs")
    if size is None or dec(size) == Decimal("10"):
        Delivery = _model("finished_store.WarehouseDelivery")
        pending += _remainder_sum(
            Delivery.objects.filter(material_type=material,
                                    status__in=("pending", "partial")),
            "quantity", "received_quantity")
    return pending


def pending_bran_bags(material):
    from .models import BranCollection
    total = 0
    for c in BranCollection.objects.filter(
            material=material, status__in=("pending_gm", "partial")):
        total += c.bags - (c.confirmed_bags or 0) - (c.shortage_qty or 0)
    return total


def _legacy_total(model_label, status, as_of=None, **flt):
    """Website legacy money sends (SalesManagerPayment /
    GMRemittance) are the same money movements as MoneyHandover
    sends, recorded on the website: pending is Pending separate,
    confirmed deducts. They must move the same figures, or a
    website send would never reduce what is owed.
    ``status`` is 'pending' or 'confirmed'; at ``as_of`` a send
    confirmed after that date was still Pending then."""
    Model = _model(model_label)
    if Model is None:
        return Decimal("0")
    pending_status = ("pending_gm" if "SalesManagerPayment" in model_label
                      else "pending_md")
    total = Decimal("0")
    for row in Model.objects.filter(**flt):
        amount = dec(row.amount_cash) + dec(row.amount_transfer)
        confirmed_on = (row.confirmed_at.date()
                        if getattr(row, "confirmed_at", None) else None)
        if status == "confirmed":
            if row.status != "confirmed":
                continue
            if as_of and (confirmed_on or row.date) > as_of:
                continue
        else:
            if as_of and row.date > as_of:
                continue
            if row.status == pending_status:
                pass
            elif row.status == "confirmed" and as_of \
                    and confirmed_on and confirmed_on > as_of:
                pass
            else:
                continue
        total += amount
    return total


def legacy_sm_confirmed(sm_id=None, as_of=None):
    flt = {"sales_manager_id": sm_id} if sm_id else {}
    return _legacy_total("sales.SalesManagerPayment", "confirmed",
                         as_of=as_of, **flt)


def legacy_sm_pending(sm_id=None, as_of=None):
    flt = {"sales_manager_id": sm_id} if sm_id else {}
    return _legacy_total("sales.SalesManagerPayment", "pending",
                         as_of=as_of, **flt)


def legacy_gm_confirmed(gm_id=None, as_of=None):
    flt = {"recorded_by_id": gm_id} if gm_id else {}
    return _legacy_total("sales.GMRemittance", "confirmed",
                         as_of=as_of, **flt)


def legacy_gm_pending(gm_id=None, as_of=None):
    flt = {"recorded_by_id": gm_id} if gm_id else {}
    return _legacy_total("sales.GMRemittance", "pending",
                         as_of=as_of, **flt)


def money_pending(user_id, source=None):
    """Money sent by this person, not yet accepted by the receiver.
    Includes website legacy sends: an SM payment waiting for the
    GM (no source) and a GM direct-sale remittance waiting for
    the MD (direct_sales source)."""
    Handover = _model("commerce.MoneyHandover")
    Receipt = _model("commerce.MoneyHandoverReceipt")
    qs = Handover.objects.filter(sender_id=user_id,
                                 status__in=OPEN_MONEY_STATUSES)
    if source is not None:
        qs = qs.filter(source=source)
    sent = qs.aggregate(n=Sum("amount"))["n"] or Decimal("0")
    received = Receipt.objects.filter(handover__in=qs).exclude(
        corrections__status="approved").aggregate(n=Sum("amount"))["n"] \
        or Decimal("0")
    pending = dec(sent) - dec(received)
    if source is None:
        pending += legacy_sm_pending(sm_id=user_id)
    if source in (None, "direct_sales"):
        pending += legacy_gm_pending(gm_id=user_id)
    return pending


def incoming_pending(user_id):
    """Goods/money waiting for this person to accept, by kind/material."""
    out = {}
    Transfer = _model("bag_stock.ProductionTransfer")
    for mat in MATERIALS:
        out[("clean_bags", mat)] = _remainder_sum(
            Transfer.objects.filter(recipient_id=user_id, material=mat,
                                    status__in=OPEN_GOODS_STATUSES),
            "bags", "received_bags")
    Sales = _model("bag_stock.SalesGoodsHandover")
    for mat in MATERIALS:
        out[("packs", mat)] = _remainder_sum(
            Sales.objects.filter(recipient_id=user_id, material=mat,
                                 status__in=OPEN_GOODS_STATUSES),
            "packs", "received_packs")
    Finished = _model("bag_stock.FinishedHandover")
    for mat in MATERIALS:
        out[("finished_packs", mat)] = _remainder_sum(
            Finished.objects.filter(recipient_id=user_id, material=mat,
                                    status__in=OPEN_GOODS_STATUSES),
            "packs", "received_packs", "returned_packs")
    out[("money", None)] = money_incoming(user_id)
    return out


def money_incoming(user_id):
    Handover = _model("commerce.MoneyHandover")
    Receipt = _model("commerce.MoneyHandoverReceipt")
    qs = Handover.objects.filter(recipient_id=user_id,
                                 status__in=OPEN_MONEY_STATUSES)
    sent = qs.aggregate(n=Sum("amount"))["n"] or Decimal("0")
    received = Receipt.objects.filter(handover__in=qs).exclude(
        corrections__status="approved").aggregate(n=Sum("amount"))["n"] \
        or Decimal("0")
    incoming = dec(sent) - dec(received)
    # Website legacy sends wait for the GM (SM payments) / MD
    # (GM remittances) by role, not by a named recipient.
    try:
        User = _model("accounts.User")
        user = User.objects.filter(pk=user_id).first()
        from . import auth as _auth
        role = _auth.role_of(user) if user is not None else None
    except Exception:
        role = None
    if role == "gm":
        incoming += legacy_sm_pending()
    elif role == "md":
        incoming += legacy_gm_pending()
    return incoming


# ------------------------------------------------------------- bran ------
def bran_balances():
    from .request_cache import memo as _memo
    return _memo(("bran_balances",), lambda: _bran_balances_impl())


def _bran_balances_impl():
    """One bran balance per material, unit bags: total/pending/available."""
    from .custody import bran_balance
    totals = bran_balance()
    return {mat: balance_row("bran_bags", f"Bran {mat.title()}", mat,
                             "bags", totals[mat],
                             pending=pending_bran_bags(mat))
            for mat in MATERIALS}


# ------------------------------------------------- factory locations -----
def _pos(material, location):
    Position = _model("bag_stock.BagPosition")
    row = Position.objects.filter(material=material,
                                  location=location).first()
    return row.bags if row else 0


def _sum_field(label, field, **flt):
    Model = _model(label)
    return Model.objects.filter(**flt).aggregate(n=Sum(field))["n"] or 0


def _warehouse_received(material):
    Delivery = _model("finished_store.WarehouseDelivery")
    total = 0
    for o in Delivery.objects.filter(material_type=material, status__in=(
            "accepted", "partial", "closed_with_shortage",
            "shortage_waiting_md")):
        total += int(o.received_quantity or 0) or (
            int(o.quantity or 0) if o.status == "accepted" else 0)
    return total


def _warehouse_pending(material):
    Delivery = _model("finished_store.WarehouseDelivery")
    return _remainder_sum(
        Delivery.objects.filter(material_type=material,
                                status__in=("pending", "partial")),
        "quantity", "received_quantity")


def officer_ids_for_role(role):
    """Staff ids whose effective role is `role` (small staff list;
    role_of is request-memoised). GM officer stock is never Sales
    Manager stock, however large the sales history is."""
    from .request_cache import memo as _memo
    return _memo(("officer_ids_for_role", role),
                 lambda: _officer_ids_for_role_impl(role))


def _officer_ids_for_role_impl(role):
    User = _model("accounts.User")
    from . import auth as _auth
    return [u.pk for u in User.objects.all()
            if _auth.role_of(u) == role]


def warehouse_net(material):
    """Net packs still with warehouses for one material.

    total   = received - sold recorded on warehouse results
              - returned packs the finished store accepted
    pending = returned packs still waiting acceptance (still in
              warehouse custody, so inside total)
    available = total - pending = the warehouse account still_hold
    incoming  = deliveries sent, not yet received (not in total)

    Reuses contract_b.warehouse_account_rows (the one warehouse
    account logic: snapshot prices, legacy money-only payments
    derived to packs once, returns). Imported lazily: contract_b
    does not import balances, so there is no cycle."""
    from .contract_b import warehouse_account_rows
    received = sold = Decimal("0")
    returned_accepted = returned_pending = incoming = 0
    for account in warehouse_account_rows():
        bm = (account.get("by_material") or {}).get(material) or {}
        received += dec(bm.get("received"))
        sold += dec(bm.get("packs_sold"))
        returned_accepted += int(bm.get("returned_accepted") or 0)
        returned_pending += int(bm.get("returned_pending") or 0)
        incoming += int(bm.get("packs_pending") or 0)
    total = received - sold - Decimal(returned_accepted)
    return {"received": received, "sold_recorded": sold,
            "returned_accepted": returned_accepted,
            "returned_pending": returned_pending,
            "incoming_pending": incoming, "total": total,
            "pending": returned_pending,
            "still_hold": total - Decimal(returned_pending)}


def sales_manager_rows(loc=None):
    """Combined Sales-managers packs rows (SM + team), one per
    material: total = sales_packs + team_packs, pending = team packs
    (with the team, waiting sale/return), available = SM packs.
    This is the row the MD "Sales managers" card and its detail both
    read (2026-12-30f); the detail must never fall back to summing
    money history because this row was missing from custody."""
    loc = loc if loc is not None else location_totals()
    rows = []
    for mat in MATERIALS:
        sales = (loc.get("sales_packs") or {}).get(mat) or {}
        team = (loc.get("team_packs") or {}).get(mat) or {}
        row = balance_row(
            "packs_in_hand", f"Packs {mat.title()}", mat, "packs",
            dec(sales.get("total")) + dec(team.get("total")),
            pending=dec(team.get("pending")), pack_size_kg=10)
        row["scope"] = "location"
        row["sales_manager_packs"] = row["total"]
        row["basis"] = ("Sales Manager packs + team packs only; "
                        "GM officer packs are gm_packs, separate.")
        rows.append(row)
    return rows


def stock_by_location():
    from .request_cache import memo as _memo
    return _memo(("stock_by_location",), lambda: _stock_by_location_impl())


def _stock_by_location_impl():
    """Real stock at every location, maize/wheat separate, each row the
    one balance shape. Zero is shown as 0 -- never a dash/unknown."""
    rows = []
    bran = bran_balances()
    for mat in MATERIALS:
        clean_total = _pos(mat, "clean_store")
        clean_pending = pending_clean_bags(mat)
        flour_rows = list(_model("bag_stock.PowderHolding").objects.filter(
            material=mat))
        flour_known = [r.kg for r in flour_rows if r.kg is not None]
        flour_total = sum(flour_known, Decimal("0"))
        prod_packs_total = _sum_field(
            "bag_stock.FinishedProductionStock", "packs", material=mat)
        prod_packs_pending = 0
        Handover = _model("bag_stock.FinishedHandover")
        prod_packs_pending = _remainder_sum(
            Handover.objects.filter(material=mat,
                                    status__in=OPEN_GOODS_STATUSES),
            "packs", "received_packs", "returned_packs")
        fin_total = _sum_field("bag_stock.FinishedStoreStock", "packs",
                               material=mat)
        fin_pending = pending_finished_packs(mat)
        # Sales packs = Sales Manager officers only. The GM's own
        # direct-sale packs live in the same table but are gm_packs,
        # separate everywhere (2026-12-30g).
        sales_total = _sum_field(
            "bag_stock.SalesManagerStock", "packs", material=mat,
            officer_id__in=officer_ids_for_role("sales_manager"))
        gm_total = _sum_field(
            "bag_stock.SalesManagerStock", "packs", material=mat,
            officer_id__in=officer_ids_for_role("gm"))
        wh = warehouse_net(mat)
        try:
            from .team_sales import all_team_goods
            team_total = dec(all_team_goods().get(mat))
        except Exception:
            team_total = Decimal("0")
        rows.extend([
            balance_row("raw_store_bags", f"Raw {mat.title()}", mat, "bags",
                        _pos(mat, "raw_store")),
            balance_row("cleaning_bags", f"Cleaning {mat.title()}", mat,
                        "bags", _pos(mat, "cleaning"),
                        pending=_pos(mat, "cleaning")),
            balance_row("clean_store_bags", f"Clean {mat.title()}", mat,
                        "bags", clean_total, pending=clean_pending),
            # Waiting for production = clean bags sent, not yet accepted.
            balance_row("waiting_for_production_bags",
                        f"Waiting {mat.title()}", mat, "bags",
                        clean_pending, pending=clean_pending),
            balance_row("production_bags", f"Production {mat.title()}", mat,
                        "bags", _sum_field(
                            "bag_stock.ProductionHolding", "bags",
                            material=mat)),
            balance_row("milled_flour", f"Flour {mat.title()}", mat, "kg",
                        flour_total),
            balance_row("production_packs", f"Pack {mat.title()}", mat,
                        "packs", prod_packs_total,
                        pending=prod_packs_pending, pack_size_kg=10),
            balance_row("finished_store_packs", f"Finished {mat.title()}",
                        mat, "packs", fin_total, pending=fin_pending,
                        pack_size_kg=10),
            balance_row("sales_packs", f"Sales {mat.title()}", mat, "packs",
                        sales_total, pack_size_kg=10),
            balance_row("gm_packs", f"GM {mat.title()}", mat, "packs",
                        gm_total, pack_size_kg=10),
            balance_row("team_packs", f"Team {mat.title()}", mat, "packs",
                        team_total, pending=team_total, pack_size_kg=10),
            balance_row("warehouse_packs", f"Warehouse {mat.title()}",
                        mat, "packs", wh["total"],
                        pending=wh["pending"],
                        incoming=wh["incoming_pending"],
                        pack_size_kg=10),
            bran[mat],
        ])
        _wh_row = rows[-2]
        _wh_row.update({
            "received_packs": num(wh["received"]),
            "sold_packs": num(wh["sold_recorded"]),
            "sold_recorded_packs": num(wh["sold_recorded"]),
            "returned_accepted": wh["returned_accepted"],
            "returned_pending": wh["returned_pending"],
            "still_hold": num(wh["still_hold"]),
            "basis": ("Net still with warehouses: received - sold "
                      "recorded - returns accepted. Pending = "
                      "returns waiting acceptance; Available = "
                      "still_hold."),
        })
        rows[-5]["basis"] = "Sales Manager officers only (not GM)."
        rows[-4]["basis"] = "GM officer packs for direct sales."
        if flour_rows and len(flour_known) < len(flour_rows):
            # Unknown flour (NULL holding) is flagged, not shown as 0
            # pretending to be the whole truth.
            rows[-8]["unknown_officers"] = len(flour_rows) - len(flour_known)
    return rows


def location_totals():
    from .request_cache import memo as _memo
    return _memo(("location_totals",), lambda: _location_totals_impl())


def _location_totals_impl():
    """{key: {material: row}} convenience for aggregates/hero chain."""
    out = {}
    for row in stock_by_location():
        out.setdefault(row["key"], {})[row["material"]] = row
    return out


# ------------------------------------------------------- GM money pools --
def gm_money_pools(gm):
    from .request_cache import memo as _memo
    return _memo(("gm_money_pools", getattr(gm, "pk", None)),
                 lambda: _gm_money_pools_impl(gm))


def _gm_money_pools_impl(gm):
    """GM money split by source pool, each {total,pending,available}.

    direct_sales        = GM direct-sale money received, still held
                          (plus any unattributed opening money in
                          his hands, so the pool is what he can
                          actually send / owes)
    sales_manager_money = SM money the GM has accepted, still held
    bran_money          = bran cash recorded by the GM, still held
    Sends to MD recorded with a source deduct from that pool only;
    legacy sends with no source are attributed across the pools in
    proportion (the pre-2026-12-29 behaviour), so old figures reconcile.
    Website GM remittances are direct-source sends. Pending sends
    reserve their pool (Available -> Pending); each pool's
    Available is that source's not-yet-sent figure.
    """
    from .custody import direct_sales_money
    Receipt = _model("commerce.MoneyHandoverReceipt")
    BrandSale = _model("production.BrandSale")

    def accepted_receipts(**flt):
        return dec(Receipt.objects.filter(**flt).exclude(
            corrections__status="approved").aggregate(
            n=Sum("amount"))["n"])

    direct_gross = {m: dec(direct_sales_money(m, gm)) for m in MATERIALS}
    # Manager money received, allocated per material by sender sold mix
    # (handovers carry no material; this allocation is labelled as such).
    from .custody import _manager_money_allocation
    manager_held_mat, manager_received_mat, _legacy_sent = \
        _manager_money_allocation(gm)
    manager_received = sum(manager_received_mat.values(), Decimal("0"))
    bran_cash = dec(BrandSale.objects.filter(recorded_by_id=gm.pk)
                    .aggregate(n=Sum("amount_cash"))["n"])
    bran_transfer = dec(BrandSale.objects.filter(recorded_by_id=gm.pk)
                        .aggregate(n=Sum("amount_transfer"))["n"])

    Opening = _model("api_v1.OpeningBalance")
    opening_money = dec(Opening.objects.filter(
        staff_id=gm.pk, balance_type="money").aggregate(
        n=Sum("delta"))["n"]) if Opening is not None else Decimal("0")
    gross = {
        "direct_sales": sum(direct_gross.values(), Decimal("0"))
        + opening_money,
        "sales_manager_money": manager_received,
        "bran_money": bran_cash + bran_transfer,
    }
    # Accepted GM->MD sends, by recorded source; legacy proportional.
    sent = {k: Decimal("0") for k in gross}
    for source in gross:
        sent[source] = accepted_receipts(
            handover__sender_id=gm.pk, handover__route="gm_to_md",
            handover__source=source)
    sent["direct_sales"] += legacy_gm_confirmed(gm_id=gm.pk)
    legacy_sent = accepted_receipts(
        handover__sender_id=gm.pk, handover__route="gm_to_md",
        handover__source="")
    pool_total = sum(gross.values(), Decimal("0"))
    if legacy_sent and pool_total > 0:
        for k in gross:
            sent[k] += legacy_sent * gross[k] / pool_total
    pending = {k: money_pending(gm.pk, source=k) for k in gross}
    legacy_pending = money_pending(gm.pk, source="")
    if legacy_pending and pool_total > 0:
        for k in gross:
            pending[k] += legacy_pending * gross[k] / pool_total

    pools = {}
    for k in gross:
        total = gross[k] - sent[k]
        pools[k] = {
            "source": k,
            "gross": num(gross[k]),
            "sent_to_md": num(sent[k]),
            "total": num(total),
            "pending": num(pending[k]),
            "available": num(total - pending[k]),
            "balance": num(total - pending[k]),
        }
    pools["direct_sales"]["opening_money"] = num(opening_money)
    pools["direct_sales"]["by_material"] = {
        m: num(direct_gross[m]) for m in MATERIALS}
    pools["sales_manager_money"]["by_material"] = {
        m: num(manager_held_mat[m]) for m in MATERIALS}
    pools["bran_money"]["transfer_recorded"] = num(bran_transfer)
    return pools


def gm_source_balance(gm, source):
    pools = gm_money_pools(gm)
    pool = pools.get(source)
    return dec(pool["available"]) if pool else Decimal("0")


def gm_direct_available_and_pending(gm):
    """Direct-sales pool Available (not yet sent to MD), with a
    handful of aggregate queries instead of the full pools
    computation (website pages call this per render; free-tier
    query budget). Same formula as gm_money_pools' direct pool:
    direct money received - direct-source sends accepted or
    Pending - legacy unsourced sends' proportional share."""
    from django.db.models import F, Q
    Receipt = _model("commerce.MoneyHandoverReceipt")
    Handover = _model("commerce.MoneyHandover")
    Direct = _model("sales.DirectSalePayment")
    Follow = _model("sales.DirectSaleFollowUpPayment")
    statuses = ("completed", "confirmed")
    direct_gross = dec(Direct.objects.filter(
        recorded_by_id=gm.pk, status__in=statuses).aggregate(
        n=Sum(F("amount_received_cash")
              + F("amount_received_transfer")))["n"])
    if Follow is not None:
        direct_gross += dec(Follow.objects.filter(
            sale__recorded_by_id=gm.pk,
            sale__status__in=statuses).aggregate(
            n=Sum("amount"))["n"])
    sent = Receipt.objects.filter(
        handover__sender_id=gm.pk, handover__route="gm_to_md"
    ).exclude(corrections__status="approved").aggregate(
        direct=Sum("amount",
                   filter=Q(handover__source="direct_sales")),
        unsourced=Sum("amount", filter=Q(handover__source="")))
    open_qs = Handover.objects.filter(
        sender_id=gm.pk, status__in=OPEN_MONEY_STATUSES)
    pending_sent = open_qs.aggregate(
        direct=Sum("amount", filter=Q(source="direct_sales")),
        unsourced=Sum("amount", filter=Q(source="")))
    pending_received = Receipt.objects.filter(
        handover__in=open_qs).exclude(
        corrections__status="approved").aggregate(
        direct=Sum("amount",
                   filter=Q(handover__source="direct_sales")),
        unsourced=Sum("amount", filter=Q(handover__source="")))
    direct_sent = dec(sent["direct"]) + legacy_gm_confirmed(gm.pk)
    direct_pending = (dec(pending_sent["direct"])
                      - dec(pending_received["direct"])
                      + legacy_gm_pending(gm.pk))
    unsourced_sent = dec(sent["unsourced"])
    unsourced_pending = (dec(pending_sent["unsourced"])
                         - dec(pending_received["unsourced"]))
    if unsourced_sent or unsourced_pending:
        # Proportional share needs the other pools' gross totals.
        manager_received = dec(Receipt.objects.filter(
            actor_id=gm.pk, handover__route="sales_to_gm").exclude(
            corrections__status="approved").aggregate(
            n=Sum("amount"))["n"]) + legacy_sm_confirmed()
        BrandSale = _model("production.BrandSale")
        bran_gross = dec(BrandSale.objects.filter(
            recorded_by_id=gm.pk).aggregate(
            n=Sum(F("amount_cash") + F("amount_transfer")))["n"])
        pool_total = direct_gross + manager_received + bran_gross
        if pool_total > 0:
            share = direct_gross / pool_total
            direct_sent += unsourced_sent * share
            direct_pending += unsourced_pending * share
    return (direct_gross - direct_sent - direct_pending,
            direct_pending)


def gm_direct_available(gm):
    return gm_direct_available_and_pending(gm)[0]
