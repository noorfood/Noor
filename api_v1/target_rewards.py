"""Target rewards (owner 2026-12-25), separate from retained commission.

MD sets a target (packs and/or amount), a reward amount and a period for
a sales manager. Progress is computed from reported sales in the period
(material/pack-size matched). When the target is hit the MD is notified;
the reward stays pending until the MD pays it (MD only).
"""
import logging
from decimal import Decimal

from django.apps import apps
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

_log = logging.getLogger(__name__)


def _dec(v):
    try:
        return Decimal(str(v or 0))
    except Exception:
        return Decimal("0")


def _money(v):
    return format(_dec(v).quantize(Decimal("0.01")), "f")


def _notify(event, **kw):
    try:
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        _log.exception("target notification failed: %s", event)
        return None


def target_progress(target):
    """Progress dict from commerce reported sales in the target period."""
    ReportedSale = apps.get_model("commerce.ReportedSale")
    start, end = target.period_bounds()
    size = _dec(str(target.product_size).replace("kg", "") or "10")
    qs = ReportedSale.objects.filter(
        recorded_by_id=target.sales_manager_id, material=target.material_type,
        pack_size_kg=size, date__gte=start, date__lte=end)
    agg = qs.aggregate(packs=Sum("packs"), gross=Sum("total"),
                       commission=Sum("commission_amount"),
                       expected=Sum("expected_company_amount"))
    # Team sales count toward the SM target too (2026-12-27).
    TeamResult = apps.get_model("sales.SalesResult")
    team = TeamResult.objects.filter(
        recorded_by_id=target.sales_manager_id,
        material_type=target.material_type, is_corrected=False,
        date__gte=start, date__lte=end).aggregate(
        packs=Sum("qty_sold"), gross=Sum("gross_value"),
        commission=Sum("commission_amount"),
        expected=Sum("net_due_to_company"))
    packs = int(agg["packs"] or 0) + int(team["packs"] or 0)
    gross = _dec(agg["gross"]) + _dec(team["gross"])
    target_packs = int(target.target_qty or 0)
    target_amount = _dec(target.target_amount) if target.target_amount else None
    hit_packs = bool(target_packs and packs >= target_packs)
    hit_amount = bool(target_amount and gross >= target_amount)
    # If both are set, either hitting counts (MD set the bar); if only
    # one is set, that one decides.
    if target_packs and target_amount:
        hit = hit_packs or hit_amount
    elif target_amount:
        hit = hit_amount
    else:
        hit = hit_packs
    pct = None
    if target_packs:
        pct = round(packs * 100.0 / target_packs, 1)
    elif target_amount:
        pct = round(float(gross * 100 / target_amount), 1)
    return {
        "period_start": start.isoformat(), "period_end": end.isoformat(),
        "packs_sold": packs,
        "own_packs_sold": int(agg["packs"] or 0),
        "team_packs_sold": int(team["packs"] or 0),
        "own_gross_amount": _money(_dec(agg["gross"])),
        "team_gross_amount": _money(_dec(team["gross"])),
        "gross_amount": _money(gross),
        "commission_retained": _money(
            _dec(agg["commission"]) + _dec(team["commission"])),
        "expected_company_amount": _money(
            _dec(agg["expected"]) + _dec(team["expected"])),
        "target_packs": target_packs,
        "target_amount": _money(target_amount) if target_amount else None,
        "progress_pct": pct, "target_hit": hit,
    }


def bonus_amount(target, prog=None):
    """Bonus owed if hit: none=0, percentage=% of gross sales revenue
    in the target period, fixed=reward_amount. Legacy targets with a
    reward but no kind keep the fixed reward."""
    kind = getattr(target, "bonus_kind", "none") or "none"
    if kind == "none":
        # Explicit none is enforced at create (reward zeroed); a
        # legacy target with a reward and no kind is a fixed bonus.
        return _dec(target.reward_amount)
    if kind == "percentage":
        prog = prog or target_progress(target)
        return (_dec(prog["gross_amount"]) * _dec(target.bonus_percent)
                / Decimal("100")).quantize(Decimal("0.01"))
    return _dec(target.reward_amount)


def target_out(target, role=None):
    from .serializers import serialize
    out = serialize(target, role)
    prog = target_progress(target)
    out.update(prog)
    out["reward_amount"] = _money(target.reward_amount)
    out["reward_status"] = target.reward_status
    from .serializers import plain_label
    out["reward_status_label"] = plain_label(target.reward_status)
    out["status_label"] = out["reward_status_label"]
    out["material_label"] = plain_label(
        getattr(target, "material_type", ""))
    _bonus = bonus_amount(target, prog)
    out["bonus_kind"] = getattr(target, "bonus_kind", "none") or "none"
    out["bonus_percent"] = (format(_dec(target.bonus_percent).normalize(), "f")
                            if target.bonus_percent is not None else None)
    out["bonus_amount"] = _money(_bonus)
    out["reward_pending"] = bool(
        prog["target_hit"] and _bonus > 0
        and target.reward_status == "pending")
    return out


def check_target_hits(seller_id, sale_date=None):
    """After a sale: mark newly-hit targets and notify the MD once."""
    Target = apps.get_model("pricing.SalesTarget")
    User = apps.get_model("accounts.User")
    seller = User.objects.filter(pk=seller_id).first()
    hit = []
    qs = Target.objects.filter(sales_manager_id=seller_id,
                               reward_status="pending",
                               target_hit_at__isnull=True)
    for target in qs:
        start, end = target.period_bounds()
        if sale_date and not (start <= sale_date <= end):
            continue
        if not target_progress(target)["target_hit"]:
            continue
        target.target_hit_at = timezone.now()
        target.save(update_fields=["target_hit_at"])
        hit.append(target)
        _notify("target_reached", actor=seller, sender=seller,
                receiver=seller,
                extra_users=(seller,) if seller else (),
                extra_roles=("md",),
                reference=f"pricing:sales_target:{target.pk}",
                dedupe_suffix="hit",
                payload={"resource": "targets", "record_id": target.pk,
                         "target_id": target.pk,
                         "bonus_kind": getattr(target, "bonus_kind", "none"),
                         "bonus_amount": _money(bonus_amount(target)),
                         "reward_amount": _money(bonus_amount(target))})
    return hit


def retained_summary(sm_id, period_start=None, period_end=None):
    """Retained commission summary: no amount is payable by the company;
    commission was already kept by the seller at each sale."""
    ReportedSale = apps.get_model("commerce.ReportedSale")
    MoneyHandover = apps.get_model("commerce.MoneyHandover")
    qs = ReportedSale.objects.filter(recorded_by_id=sm_id)
    if period_start:
        qs = qs.filter(date__gte=period_start)
    if period_end:
        qs = qs.filter(date__lte=period_end)
    agg = qs.aggregate(packs=Sum("packs"), gross=Sum("total"),
                       commission=Sum("commission_amount"),
                       expected=Sum("expected_company_amount"))
    TeamResult = apps.get_model("sales.SalesResult")
    team_qs = TeamResult.objects.filter(
        recorded_by_id=sm_id, is_corrected=False)
    if period_start:
        team_qs = team_qs.filter(date__gte=period_start)
    if period_end:
        team_qs = team_qs.filter(date__lte=period_end)
    team = team_qs.aggregate(
        packs=Sum("qty_sold"), gross=Sum("gross_value"),
        commission=Sum("commission_amount"),
        expected=Sum("net_due_to_company"))
    # Money in hand falls only when the GM accepts (records a receipt
    # against) a handover -- a pending send still sits with the seller.
    Receipt = apps.get_model("commerce.MoneyHandoverReceipt")
    sent_qs = Receipt.objects.filter(
        handover__sender_id=sm_id, handover__route="sales_to_gm")
    if period_start:
        sent_qs = sent_qs.filter(handover__date__gte=period_start)
    if period_end:
        sent_qs = sent_qs.filter(handover__date__lte=period_end)
    sent = _dec(sent_qs.aggregate(n=Sum("amount"))["n"])
    expected = _dec(agg["expected"]) + _dec(team["expected"])
    return {
        "sales_manager_id": int(sm_id),
        "period_start": str(period_start) if period_start else None,
        "period_end": str(period_end) if period_end else None,
        "packs_sold": int(agg["packs"] or 0) + int(team["packs"] or 0),
        "gross_amount": _money(_dec(agg["gross"]) + _dec(team["gross"])),
        "commission_retained_total": _money(
            _dec(agg["commission"]) + _dec(team["commission"])),
        "commission_retained": _money(
            _dec(agg["commission"]) + _dec(team["commission"])),
        "expected_company_amount": _money(expected),
        "sent_to_gm": _money(sent),
        "accepted_by_gm": _money(sent),
        "money_in_hand": _money(expected - sent),
        "amount_payable_now": "0.00",
        "commission_model": "retained_at_sale",
        "note": ("Commission is retained by the seller at the moment of "
                 "sale. There is no commission approval or payment; the "
                 "seller sends the expected company money to the GM."),
    }
