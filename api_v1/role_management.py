"""Permanent single-holder roles with counted handovers (owner 2026-12-26).

Six roles exist permanently. A role change that replaces/removes a
holder cannot apply until the GM has counted the outgoing holder's
stock and cash (the MD counts when the GM is being changed) and the
MD has approved that count. Shortages stay recorded under the
outgoing holder. Approved balances and pending recipient work move
to the new holder; historical records keep the original actor.
Temporary cover acts under their own name while the holder is blocked;
a permanent holder may cover another role and keeps their own role.
"""
import json
import uuid
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone

from . import auth as A
from .models import (PERMANENT_ROLES, PermanentRole, RoleAssignment,
                     RoleChangeRequest, RoleCountLine)

ROLE_TITLES = dict(PERMANENT_ROLES)
LEGACY = {
    "raw_store": ("store_officer", "raw"),
    "finished_store": ("store_officer", "finished"),
    "production": ("production_officer", None),
    "sales_manager": ("sales_manager", None),
    "gm": ("manager", None),
    "md": ("md", None),
}
API_FROM_LEGACY = {v: k for k, v in LEGACY.items()}


def ok(data, status=200, **extra):
    body = {"data": data, "request_id": uuid.uuid4().hex}
    body.update(extra)
    return JsonResponse(body, status=status)


def err(status, code, message, fields=None):
    return JsonResponse({"code": code, "message": message,
                         "fields": fields or {},
                         "request_id": uuid.uuid4().hex}, status=status)


def dec(value, default=None):
    try:
        if value in (None, ""):
            return default
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


def num(value):
    d = dec(value, Decimal("0"))
    return int(d) if d == d.to_integral_value() else format(d.normalize(), "f")


def normalize_role(value, store_type=None):
    # Exact role names and codes alike (Sarah 2027-01-01):
    # "Production Officer", "Finished Goods Store Officer",
    # "General Manager (GM)", "production", "gm", ... all land
    # on the same permanent role.
    import re as _re
    value = _re.sub(r"[\s\-()]+", "_",
                    str(value or "").strip().lower()).strip("_")
    aliases = {
        "procurement": "raw_store", "procurement_officer": "raw_store",
        "raw": "raw_store", "production_officer": "production",
        "finished": "finished_store", "finished_goods": "finished_store",
        "finished_goods_store_officer": "finished_store",
        "finished_store_officer": "finished_store",
        "manager": "gm", "general_manager": "gm",
        "general_manager_gm": "gm",
        "managing_director": "md", "managing_director_md": "md",
    }
    if value in ROLE_TITLES:
        return value
    if value in aliases:
        return aliases[value]
    if value == "store_officer":
        return "finished_store" if store_type == "finished" else "raw_store"
    return None


def legacy_for(role):
    return LEGACY[role]


def user_by_id(user_id):
    from .request_cache import memo as _memo
    return _memo(("user_by_id", str(user_id)), lambda: _user_by_id_impl(user_id))


def _user_by_id_impl(user_id):
    if not str(user_id or "").isdigit():
        return None
    return A.user_model().objects.filter(pk=int(user_id)).first()


def person(user_or_id):
    u = user_or_id if hasattr(user_or_id, "pk") else user_by_id(user_or_id)
    if u is None:
        return None
    return {"id": u.pk, "username": getattr(u, "username", ""),
            "full_name": getattr(u, "full_name", "") or "",
            "status": A.user_status(u)}


def ensure_permanent_roles():
    for code, title in PERMANENT_ROLES:
        PermanentRole.objects.get_or_create(code=code,
                                            defaults={"title": title})


def legacy_holders(role):
    from .request_cache import memo as _memo
    return _memo(("legacy_holders",role), lambda: _legacy_holders_impl(role), copy_result=False)


def _legacy_holders_impl(role):
    legacy, store = LEGACY[role]
    qs = A.user_model().objects.filter(role=legacy, status="active")
    if store:
        qs = qs.filter(store_type=store)
    return list(qs.order_by("id"))


def current_assignment(role, cover=False):
    from .request_cache import memo as _memo
    return _memo(("current_assignment",role,cover), lambda: _current_assignment_impl(role, cover), copy_result=False)


def _current_assignment_impl(role, cover=False):
    return RoleAssignment.objects.filter(
        role=role, is_current=True, is_cover=cover).first()


def current_holder(role):
    from .request_cache import memo as _memo
    return _memo(("current_holder",role), lambda: _current_holder_impl(role), copy_result=False)


def _current_holder_impl(role):
    """Return (user, conflict_users). Assignment wins; an unambiguous
    legacy holder is recognised (and seeded lazily on role reads)."""
    assignment = current_assignment(role)
    if assignment:
        return user_by_id(assignment.user_id), []
    holders = legacy_holders(role)
    if len(holders) == 1:
        return holders[0], []
    if len(holders) > 1:
        return None, holders
    return None, []


def effective_holder(role):
    """(user, is_cover, conflicts): permanent holder, else the
    temporary cover acting in the role (incl. a vacant role with
    no holder at all -- Sarah 2027-01-01). Balances/duties for the
    role belong to this person while cover is active."""
    holder, conflicts = current_holder(role)
    if holder is not None or conflicts:
        return holder, False, conflicts
    cover = current_assignment(role, cover=True)
    if cover is not None:
        user = user_by_id(cover.user_id)
        if user is not None and A.user_status(user) == "active":
            return user, True, []
    return None, False, []


def holder_role(user):
    from .request_cache import memo as _memo
    return _memo(("holder_role", getattr(user,"pk",None)), lambda: _holder_role_impl(user))


def _holder_role_impl(user):
    if user is None:
        return None
    assignment = RoleAssignment.objects.filter(
        user_id=user.pk, is_current=True, is_cover=False).first()
    if assignment:
        return assignment.role
    role = getattr(user, "role", None)
    if role == "store_officer":
        api_role = ("finished_store"
                    if getattr(user, "store_type", "") == "finished"
                    else "raw_store")
    else:
        api_role = {"md": "md", "manager": "gm",
                    "sales_manager": "sales_manager",
                    "production_officer": "production"}.get(role)
    if not api_role:
        return None
    # Once a role has an assigned holder, duplicate legacy holders of
    # that role no longer act in it.
    assigned = current_assignment(api_role)
    if assigned and assigned.user_id != user.pk:
        return None
    return api_role


def effective_roles(user):
    from .request_cache import memo as _memo
    return _memo(("effective_roles", getattr(user,"pk",None)), lambda: _effective_roles_impl(user))


def _effective_roles_impl(user):
    """Every role the user may act in now.

    A permanent holder may cover another role (owner 2026-12-27) and
    keeps access to their own role while also acting for the covered
    role under their own name. The absent holder of a covered role is
    blocked from that role. Order: own permanent role first, then the
    covered role (unassigned cover therefore lists only covered role).
    """
    if user is None or A.user_status(user) != "active":
        return []
    try:
        expire_cover_if_due(user)
    except Exception:
        pass
    roles = []
    own = holder_role(user)
    if own and not current_assignment(own, cover=True):
        roles.append(own)
    cover = RoleAssignment.objects.filter(
        user_id=user.pk, is_current=True, is_cover=True).first()
    if cover and cover.role not in roles:
        roles.append(cover.role)
    return roles


def effective_role(user):
    """Primary acting role (own permanent role, else covered role).

    Endpoint dispatch selects the covered role when an endpoint is
    only open to that role, so a holder covering another role can use
    both roles' endpoints. See effective_roles().
    """
    roles = effective_roles(user)
    return roles[0] if roles else None


def sync_existing_assignments(changed_by=None):
    ensure_permanent_roles()
    for role, _title in PERMANENT_ROLES:
        if current_assignment(role):
            continue
        holders = legacy_holders(role)
        if len(holders) == 1:
            u = holders[0]
            if RoleAssignment.objects.filter(
                    user_id=u.pk, is_current=True, is_cover=False).exists():
                continue
            RoleAssignment.objects.create(
                role=role, user_id=u.pk,
                user_name=getattr(u, "full_name", "") or "",
                changed_by_id=getattr(changed_by, "pk", None),
                changed_by_name=getattr(changed_by, "full_name", "") or "",
                reason="Existing single holder")


def role_at_time(user_id, when=None):
    """Role held by a person when a record was made (report snapshot).

    Assignments for the person are fetched once per request and the
    at-time logic runs in Python (2026-12-29d query reduction: this
    was up to 4 queries per handover row)."""
    if not user_id:
        return None
    from .request_cache import memo as _memo

    def assignments():
        return list(RoleAssignment.objects.filter(
            user_id=user_id).order_by("-started_at", "-id"))
    rows = _memo(("role_assignments", user_id), assignments)
    if when is not None:
        def _covers(row):
            return (row.started_at is not None
                    and row.started_at <= when
                    and (row.ended_at is None or row.ended_at >= when))
        for row in rows:  # newest first
            if not row.is_cover and _covers(row):
                return row.role
        for row in rows:
            if row.is_cover and _covers(row):
                return row.role
        # Records made before assignments were seeded: the assignment
        # that later ended for this person is the role they held then.
        later = [r for r in rows if not r.is_cover
                 and r.ended_at is not None and r.ended_at >= when]
        if later:
            return min(later, key=lambda r: r.ended_at).role
    u = user_by_id(user_id)
    return holder_role(u) if u else None


def models_q_ended_after(when):
    from django.db.models import Q
    return Q(ended_at__isnull=True) | Q(ended_at__gte=when)


def revoke_access(user_id):
    """Immediately kill refresh tokens, devices and (via auth iat
    check against assignment changes) already-issued access tokens."""
    A.revoke_all_refresh(user_id)
    from .models import Device
    Device.objects.filter(user_id=user_id).update(is_active=False,
                                                   push_token="")


def _set_user_role(user, role):
    if role is None:
        user.role = "unassigned"
        user.store_type = None
    else:
        legacy, store = LEGACY[role]
        user.role = legacy
        user.store_type = store
    user.sales_user_type = None
    user.save(update_fields=["role", "store_type", "sales_user_type"])


def _end_assignment(role, changed_by, reason="", request=None, cover=False):
    row = current_assignment(role, cover=cover)
    if row:
        row.is_current = False
        row.ended_at = timezone.now()
        if request is not None and row.request_id is None:
            row.request = request
        row.save(update_fields=["is_current", "ended_at", "request",
                                "updated_at"])
    return row


def _start_assignment(role, user, changed_by, reason="", request=None,
                      cover=False, covers_user_id=None):
    _end_assignment(role, changed_by, reason, request, cover=cover)
    if not cover:
        # One permanent role per person.
        for row in RoleAssignment.objects.filter(
                user_id=user.pk, is_current=True, is_cover=False):
            row.is_current = False
            row.ended_at = timezone.now()
            row.save(update_fields=["is_current", "ended_at", "updated_at"])
    return RoleAssignment.objects.create(
        role=role, user_id=user.pk,
        user_name=getattr(user, "full_name", "") or "",
        is_cover=cover, covers_user_id=covers_user_id,
        changed_by_id=getattr(changed_by, "pk", None),
        changed_by_name=getattr(changed_by, "full_name", "") or "",
        request=request, reason=reason or "")


# ------------------------------------------------------------- balances ----
BALANCE_TYPES = {
    "raw_store_bags": "raw_bags",
    "cleaning_bags": "cleaning_bags",
    "clean_store_bags": "clean_bags",
    "bran_bags": "bran_bags",
    "clean_bags_in_hand": "production_bags",
    "milled_flour": "flour_kg",
    "finished_store_packs": "finished_packs",
    "money_in_hand": "money",
}
SHARED_TYPES = {"raw_bags", "cleaning_bags", "clean_bags", "bran_bags",
                "finished_packs"}


def expected_balances(user, role):
    """Stock + cash lines the counter must physically count."""
    from .custody import custody_payload, money_in_hand
    lines = []
    if user is not None:
        try:
            payload = custody_payload(user, role_override=role)
        except TypeError:
            payload = custody_payload(user)
        for b in payload["balances"]:
            key = b["key"]
            if role == "md" and key not in (
                    "money_in_hand", "packs_in_hand",
                    "packs_pending", "finished_store_packs"):
                continue  # MD company totals are not custody; his own
                # packs/Pending and money are counted.
            if role == "gm" and key.startswith(
                    ("direct_sales", "manager_money")):
                continue  # money line below is the physical cash
            balance_type = BALANCE_TYPES.get(key)
            if key == "packs_in_hand":
                balance_type = ("production_packs" if role == "production"
                                else "packs")
            if not balance_type:
                continue
            lines.append({
                "role": role, "outgoing_user_id": user.pk,
                "balance_key": key, "balance_type": balance_type,
                "label": b["label"], "material": b.get("material") or "",
                "unit": b.get("unit") or "",
                "pack_size_kg": b.get("pack_size_kg") or 10,
                "expected_quantity": num(b["quantity"]),
            })
    if role in ("sales_manager", "gm", "md") and user is not None:
        if not any(l["balance_type"] == "money" for l in lines):
            lines.append({
                "role": role, "outgoing_user_id": user.pk,
                "balance_key": "money_in_hand", "balance_type": "money",
                "label": "Cash", "material": "", "unit": "naira",
                "pack_size_kg": 10,
                "expected_quantity": num(money_in_hand(user, role)),
            })
    if not lines:
        lines.append({
            "role": role,
            "outgoing_user_id": user.pk if user else None,
            "balance_key": "money_in_hand", "balance_type": "money",
            "label": "Cash", "material": "", "unit": "naira",
            "pack_size_kg": 10, "expected_quantity": 0,
        })
    return lines


def _set_balance(staff, line, quantity, entered_by, note):
    """Set one approved balance for staff (or shared role stock)."""
    from .models import OpeningBalance
    from .stage2 import _apply_opening, _current_opening_value
    balance_type = line["balance_type"]
    material = line.get("material") or ""
    size = dec(line.get("pack_size_kg"), Decimal("10"))
    quantity = dec(quantity, Decimal("0"))
    # Derived balances (bran/money) use OpeningBalance delta; compute
    # against the target staff member's current derived value.
    current = _current_opening_value(staff, balance_type, material, size,
                                     role=line.get("role"))
    OpeningBalance.objects.create(
        staff_id=staff.pk, balance_type=balance_type, material=material,
        pack_size_kg=size, quantity=quantity, delta=quantity - current,
        entered_by_id=entered_by.pk, note=note[:500])
    _apply_opening(staff, balance_type, material, size, quantity,
                   quantity - current)


def _zero_personal_balances(user, role, lines, entered_by, note):
    for line in lines:
        if line["balance_type"] in SHARED_TYPES:
            continue
        zero = dict(line)
        _set_balance(user, zero, Decimal("0"), entered_by, note)


def _apply_counted_balances(outgoing, incoming, role, lines, entered_by,
                            note):
    """Approved counted stock/cash continues with the new holder.

    Shared location stock is set to the counted figure. Personal
    custody is zeroed for the outgoing holder and credited at the
    counted figure to the incoming holder (or held in the approved
    count lines when the role is left empty)."""
    for line in lines:
        counted = dec(line.get("counted_quantity"),
                      dec(line.get("expected_quantity"), Decimal("0")))
        if line["balance_type"] in SHARED_TYPES:
            anchor = incoming or outgoing
            if anchor is not None:
                _set_balance(anchor, line, counted, entered_by, note)
            continue
        if outgoing is not None and (incoming is None
                                     or outgoing.pk != incoming.pk):
            _set_balance(outgoing, line, Decimal("0"), entered_by, note)
        if incoming is not None:
            _set_balance(incoming, line, counted, entered_by, note)


PENDING_MODELS = [
    ("bag_stock.ProductionTransfer", ("pending",)),
    ("bag_stock.FinishedHandover", ("pending", "partial", "disputed")),
    ("bag_stock.SalesGoodsHandover", ("pending", "disputed")),
    ("commerce.MoneyHandover", ("pending", "partial")),
]


def transfer_pending_work(outgoing_id, incoming_id):
    """Pending work addressed to the role continues with new holder."""
    moved = {}
    if not outgoing_id or not incoming_id or outgoing_id == incoming_id:
        return moved
    for label, statuses in PENDING_MODELS:
        model = apps.get_model(label)
        n = model.objects.filter(
            recipient_id=outgoing_id, status__in=statuses).update(
            recipient_id=incoming_id)
        if n:
            moved[label] = n
    return moved


def _audit(actor, action, description, object_id=""):
    try:
        AuditLog = apps.get_model("audit.AuditLog")
        AuditLog.objects.create(
            user_id=getattr(actor, "pk", None),
            user_name=getattr(actor, "full_name", "") or "",
            user_role=effective_role(actor) or "",
            module="api_v1", action=action,
            object_type="api_v1.RoleChangeRequest",
            object_id=str(object_id), description=description)
    except Exception:
        pass


def _notify(user, actor, title, body, reference):
    if user is None:
        return
    try:
        from .notifications import notify_event
        _rid = reference.rsplit(":", 1)[-1]
        notify_event("staff_changed", actor=actor, sender=actor,
                     receiver=user, extra_users=(user,),
                     reference=reference, title=title, body=body,
                     dedupe_suffix=f"{reference}:{timezone.now().isoformat()}",
                     payload={"resource": "roles-cover", "record_id": int(_rid) if _rid.isdigit() else user.pk,
                              "action": "role_change",
                              "role_change_id": int(_rid) if _rid.isdigit() else None})
    except Exception:
        pass


# -------------------------------------------------------------- outputs ----
def assignment_out(row):
    return {
        "id": row.pk, "role": row.role,
        "role_title": ROLE_TITLES.get(row.role, row.role),
        "user": person(row.user_id), "user_id": row.user_id,
        "user_name": row.user_name, "is_current": row.is_current,
        "is_cover": row.is_cover, "covers_user_id": row.covers_user_id,
        "covers_user": person(row.covers_user_id),
        "covers_user_name": (person(row.covers_user_id) or {}).get("full_name"),
        "cover_until": (row.cover_until.isoformat()
                        if getattr(row, "cover_until", None) else None),
        "until": (row.cover_until.isoformat()
                  if getattr(row, "cover_until", None) else None),
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
        "changed_by": person(row.changed_by_id),
        "changed_by_id": row.changed_by_id,
        "changed_by_name": row.changed_by_name,
        "request_id": row.request_id, "reason": row.reason,
        "vacant_role": bool(row.is_cover and not row.covers_user_id),
        "role_vacant": bool(row.is_cover and not row.covers_user_id),
        "holder_vacant": bool(row.is_cover and not row.covers_user_id),
        "status": "active" if row.is_current else "ended",
        "status_label": "Active" if row.is_current else "Ended",
        "viewer_status": "active" if row.is_current else "ended",
    }


def request_out(req, user=None, role=None):
    lines = []
    for line in req.count_lines.all():
        lines.append({
            "id": line.pk, "role": line.role,
            "role_title": ROLE_TITLES.get(line.role, line.role),
            "outgoing_user_id": line.outgoing_user_id,
            "outgoing": person(line.outgoing_user_id),
            "balance_key": line.balance_key,
            "balance_type": line.balance_type, "label": line.label,
            "material": line.material,
            "material_label": line.material.title() if line.material else None,
            "unit": line.unit,
            "unit_label": "₦" if line.unit == "naira" else line.unit,
            "pack_size_kg": num(line.pack_size_kg),
            "expected_quantity": num(line.expected_quantity),
            "counted_quantity": (num(line.counted_quantity)
                                 if line.counted_quantity is not None
                                 else None),
            "difference": (num(line.difference)
                           if line.difference is not None else None),
            "shortage": (num(-line.difference)
                         if line.difference is not None
                         and line.difference < 0 else 0),
            "note": line.note,
        })
    from .serializers import plain_label
    _viewer = req.status
    _label = plain_label(req.status)
    if req.status == "pending_md_review" and role == "md":
        _viewer, _label = "waiting", "Waiting"
    elif req.status in ("pending_count", "recount_requested") and role == "gm":
        _viewer, _label = "waiting", "Waiting"
    elif req.status in ("pending_md_review", "pending_count",
                        "recount_requested"):
        _viewer, _label = "pending", "Pending"
    return {
        "id": req.pk, "action": req.action,
        "action_label": plain_label(req.action),
        "status": req.status, "viewer_status": _viewer,
        "status_label": _label, "role": req.role,
        "role_title": ROLE_TITLES.get(req.role, req.role),
        "second_role": req.second_role or None,
        "second_role_title": ROLE_TITLES.get(req.second_role),
        "outgoing": person(req.outgoing_user_id),
        "incoming": person(req.incoming_user_id),
        "second_outgoing": person(req.second_outgoing_user_id),
        "requested_by": person(req.requested_by_id),
        "count_by": person(req.count_by_id),
        "counted_at": req.counted_at.isoformat() if req.counted_at else None,
        "decided_by": person(req.decided_by_id),
        "decided_at": req.decided_at.isoformat() if req.decided_at else None,
        "applied_at": req.applied_at.isoformat() if req.applied_at else None,
        "reason": req.reason, "decision_note": req.decision_note,
        "count_lines": lines, "differences": req.differences,
        "created_at": req.created_at.isoformat() if req.created_at else None,
    }


def roles_payload():
    sync_existing_assignments()
    rows = []
    for code, title in PERMANENT_ROLES:
        holder, conflicts = current_holder(code)
        cover_row = current_assignment(code, cover=True)
        rows.append({
            "code": code, "role": code, "title": title,
            "permanent": True, "can_delete": False,
            "holder": person(holder),
            "cover": person(cover_row.user_id) if cover_row else None,
            "cover_assignment_id": cover_row.pk if cover_row else None,
            "conflict": bool(conflicts),
            "conflict_holders": [person(u) for u in conflicts],
            "vacant": holder is None and not conflicts,
            "vacant_covered": bool(holder is None and cover_row),
            "cover_vacant_role": bool(holder is None and cover_row),
            # Cover may be assigned for any role except MD,
            # vacant or held (Sarah 2027-01-01).
            "coverable": code != "md" and not conflicts,
            "can_assign_cover": code != "md" and not conflicts,
            "assignable_on_add_staff": bool(
                holder is None and not conflicts and code != "md"),
        })
    return rows


# ------------------------------------------------------------ workflow ----
def _count_required_for(req):
    return req.outgoing_user_id is not None or \
        req.second_outgoing_user_id is not None


def _counter_role(req):
    """GM counts, except the GM's own change is counted by the MD."""
    roles_changed = {req.role, req.second_role}
    outgoing_ids = {req.outgoing_user_id, req.second_outgoing_user_id}
    gm_holder, _ = current_holder("gm")
    if "gm" in roles_changed or (gm_holder and gm_holder.pk in outgoing_ids):
        return "md"
    return "gm"


def create_request(data, actor):
    action = str(data.get("action") or "").strip().lower()
    role = normalize_role(data.get("role"), data.get("store_type"))
    second_role = normalize_role(data.get("second_role")
                                 or data.get("to_role")
                                 or data.get("new_role"))
    if action not in dict(RoleChangeRequest.ACTIONS):
        return err(422, "validation_failed", "Choose the role change.",
                   {"action": ["Use assign, change, swap, remove_role, "
                               "remove_staff or resolve_conflict."]})
    if not role:
        return err(422, "validation_failed", "Choose a permanent role.",
                   {"role": ["Unknown role."]})
    sync_existing_assignments(actor)
    holder, conflicts = current_holder(role)
    incoming = user_by_id(data.get("incoming_staff_id")
                          or data.get("incoming_user_id")
                          or data.get("staff_id") or data.get("user_id"))
    outgoing = holder
    second_outgoing = None

    if action == "assign":
        if incoming is None:
            return err(422, "validation_failed", "Choose the staff member.",
                       {"incoming_staff_id": ["Required."]})
        if conflicts:
            return err(409, "role_conflict",
                       "This role has more than one holder. Resolve the "
                       "conflict first.",
                       {"conflict_holders": [u.pk for u in conflicts]})
        if holder_role(incoming) not in (None, role):
            return err(409, "staff_has_role",
                       "This staff member already holds another role. "
                       "Use change or swap.")
        if holder and holder.pk == incoming.pk:
            return err(409, "already_holder",
                       "This staff member already holds the role.")
        # Vacant role: direct assignment below, no count (Sarah
        # 2027-01-01, even with no GM). Occupied role: this is a
        # replacement, so the existing counted transfer flow
        # (pending_count) stands, like swap/removal.
    elif action == "resolve_conflict":
        if incoming is None or incoming.pk not in [u.pk for u in conflicts]:
            return err(422, "validation_failed",
                       "Choose one of the current duplicate holders.",
                       {"incoming_staff_id": ["Choose a duplicate holder."]})
        outgoing = incoming
    elif action == "change":
        # Staff member (outgoing) moves from role to second_role.
        if not second_role or second_role == role:
            return err(422, "validation_failed",
                       "Choose the new role.",
                       {"second_role": ["Choose a different role."]})
        if holder is None:
            return err(409, "role_vacant", "This role has no holder.")
        dest_holder, dest_conflicts = current_holder(second_role)
        if dest_conflicts:
            return err(409, "role_conflict",
                       "The destination role has duplicate holders.")
        if dest_holder is not None:
            return err(409, "role_occupied",
                       "The destination role is occupied. Use swap.")
        incoming = holder
        if role == "md":
            return err(409, "md_never_empty",
                       "The MD role must never be left empty. Assign a "
                       "replacement MD instead.")
    elif action == "swap":
        if not second_role or second_role == role:
            return err(422, "validation_failed", "Choose the second role.",
                       {"second_role": ["Choose a different role."]})
        second_outgoing, second_conflicts = current_holder(second_role)
        if conflicts or second_conflicts:
            return err(409, "role_conflict",
                       "Resolve duplicate holders before swapping.")
        if holder is None or second_outgoing is None:
            return err(409, "role_vacant",
                       "Both roles need a holder to swap.")
        incoming = second_outgoing
    elif action in ("remove_role", "remove_staff"):
        target = user_by_id(data.get("staff_id") or data.get("user_id")
                            or data.get("outgoing_staff_id"))
        if target is not None:
            outgoing = target
            actual = holder_role(target)
            if actual:
                role = actual
        if outgoing is None:
            return err(409, "role_vacant", "This role has no holder.")
        if role == "md":
            return err(409, "md_never_empty",
                       "The MD role must never be left empty. Assign a "
                       "replacement MD first.")
        incoming = None

    # One open change per role at a time.
    open_qs = RoleChangeRequest.objects.filter(
        status__in=("pending_count", "pending_md_review",
                    "recount_requested"))
    for open_req in open_qs:
        if {role, second_role} & {open_req.role, open_req.second_role}:
            return err(409, "role_change_open",
                       "A role change for this role is already waiting "
                       "for count or MD approval.",
                       {"request_id": [open_req.pk]})

    expected = []
    if action == "swap":
        expected += expected_balances(outgoing, role)
        expected += expected_balances(second_outgoing, second_role)
    elif action == "change":
        expected += expected_balances(outgoing, role)
    elif outgoing is not None and action != "assign":
        expected += expected_balances(outgoing, role)
    elif action == "assign" and outgoing is not None:
        expected += expected_balances(outgoing, role)

    with transaction.atomic():
        req = RoleChangeRequest.objects.create(
            action=action, role=role, second_role=second_role or "",
            outgoing_user_id=outgoing.pk if outgoing else None,
            incoming_user_id=incoming.pk if incoming else None,
            second_outgoing_user_id=(second_outgoing.pk
                                     if second_outgoing else None),
            requested_by_id=actor.pk,
            reason=str(data.get("reason") or "")[:2000],
            expected_balances=expected,
            status="pending_count")
        for line in expected:
            RoleCountLine.objects.create(
                request=req, role=line["role"],
                outgoing_user_id=line["outgoing_user_id"],
                balance_key=line["balance_key"],
                balance_type=line["balance_type"], label=line["label"],
                material=line["material"], unit=line["unit"],
                pack_size_kg=dec(line["pack_size_kg"], Decimal("10")),
                expected_quantity=dec(line["expected_quantity"],
                                      Decimal("0")))
        # Empty-role assignment needs no outgoing count; the MD making
        # the request is the approver, so it applies immediately and
        # inherits any approved balances left by the previous holder.
        if action == "assign" and outgoing is None:
            _apply_request(req, actor, counted_lines=[])
            req.status = "applied"
            req.decided_by_id = actor.pk
            req.decided_at = timezone.now()
            req.applied_at = timezone.now()
            req.save(update_fields=["status", "decided_by_id",
                                    "decided_at", "applied_at",
                                    "updated_at"])
    _audit(actor, "role_change_requested",
           f"{action} {role} request {req.pk} status {req.status}", req.pk)
    if req.status == "pending_count":
        _counter_role_name = _counter_role(req)
        _counter, _c = current_holder(_counter_role_name)
        if _counter is not None and _counter.pk != actor.pk:
            _notify(_counter, actor, "Stock and cash count needed",
                    f"Count the {ROLE_TITLES.get(role, role)} holder's "
                    "stock and money for the role change.",
                    f"api:role-change:{req.pk}")
        _md, _c = current_holder("md")
        if _md is not None and _md.pk != actor.pk and (
                _counter is None or _md.pk != _counter.pk):
            _notify(_md, actor, "Role change count requested",
                    f"A count was requested for {ROLE_TITLES.get(role, role)}.",
                    f"api:role-change:{req.pk}")
    return ok(request_out(req, actor, "md"), 201)


def submit_count(req, data, actor, actor_role):
    if req.status not in ("pending_count", "recount_requested"):
        return err(409, "invalid_transition",
                   "This request is not waiting for a count.")
    required_counter = _counter_role(req)
    if actor_role != required_counter:
        who = "MD" if required_counter == "md" else "GM"
        return err(403, "forbidden_role",
                   f"The {who} must count this change.")
    submitted = data.get("count_lines") or data.get("lines") \
        or data.get("counts") or []
    if not isinstance(submitted, list) or not submitted:
        return err(422, "validation_failed",
                   "Send the counted stock and cash lines.",
                   {"count_lines": ["Required."]})

    def key_of(row):
        return (row.get("role") or req.role,
                row.get("balance_key") or row.get("key") or "",
                str(row.get("material") or "").lower(),
                format(dec(row.get("pack_size_kg"), Decimal("10")).normalize(), "f"))

    by_key = {}
    for row in submitted:
        if isinstance(row, dict):
            by_key[key_of(row)] = row
    differences = []
    with transaction.atomic():
        for line in req.count_lines.all():
            key = (line.role, line.balance_key, line.material,
                   format(line.pack_size_kg.normalize(), "f"))
            row = by_key.get(key)
            if row is None:
                return err(422, "validation_failed",
                           "Count every stock and cash line.",
                           {"count_lines": [
                               f"Missing {line.label or line.balance_key} "
                               f"{line.material}."]})
            counted = dec(row.get("counted_quantity",
                                  row.get("counted",
                                          row.get("quantity"))))
            if counted is None or counted < 0:
                return err(422, "validation_failed",
                           "Counted quantities cannot be negative.",
                           {"count_lines": ["Enter zero or a positive "
                                            "count."]})
            line.counted_quantity = counted
            line.difference = counted - line.expected_quantity
            line.note = str(row.get("note") or "")[:500]
            line.save(update_fields=["counted_quantity", "difference",
                                     "note", "updated_at"])
            if line.difference != 0:
                differences.append({
                    "role": line.role,
                    "outgoing_user_id": line.outgoing_user_id,
                    "balance_key": line.balance_key,
                    "label": line.label, "material": line.material,
                    "unit": line.unit,
                    "expected_quantity": num(line.expected_quantity),
                    "counted_quantity": num(counted),
                    "difference": num(line.difference),
                    "shortage": num(-line.difference)
                    if line.difference < 0 else 0,
                })
        req.count_by_id = actor.pk
        req.counted_at = timezone.now()
        req.differences = differences
        req.status = "pending_md_review"
        req.save(update_fields=["count_by_id", "counted_at",
                                "differences", "status", "updated_at"])
    _audit(actor, "role_change_counted",
           f"Counted role change {req.pk}; "
           f"{len(differences)} difference(s)", req.pk)
    _md, _c = current_holder("md")
    if _md is not None and _md.pk != actor.pk:
        _notify(_md, actor, "Role count ready for approval",
                f"The {ROLE_TITLES.get(req.role, req.role)} count is "
                f"ready. {len(differences)} difference(s).",
                f"api:role-change:{req.pk}")
    return ok(request_out(req, actor, actor_role))


def _lines_as_dicts(req, role=None):
    rows = []
    for line in req.count_lines.all():
        if role and line.role != role:
            continue
        rows.append({
            "role": line.role, "outgoing_user_id": line.outgoing_user_id,
            "balance_key": line.balance_key,
            "balance_type": line.balance_type, "label": line.label,
            "material": line.material,
            "material_label": line.material.title() if line.material else None,
            "unit": line.unit,
            "unit_label": "₦" if line.unit == "naira" else line.unit,
            "pack_size_kg": line.pack_size_kg,
            "expected_quantity": line.expected_quantity,
            "counted_quantity": line.counted_quantity,
        })
    return rows


def _last_approved_lines(role):
    req = RoleChangeRequest.objects.filter(
        role=role, status="applied").order_by("-applied_at", "-id").first()
    if req is None:
        return []
    return _lines_as_dicts(req, role=role)


def _apply_request(req, actor, counted_lines=None):
    """Apply an MD-approved request. Caller holds transaction."""
    outgoing = user_by_id(req.outgoing_user_id)
    incoming = user_by_id(req.incoming_user_id)
    second_outgoing = user_by_id(req.second_outgoing_user_id)
    note = f"Role change {req.pk} ({req.action} {req.role})"

    if req.action == "assign":
        lines = _lines_as_dicts(req, role=req.role)
        if outgoing is None:
            lines = _last_approved_lines(req.role)
            # Only inherit balances actually left by a removal/change;
            # lines from a previous assign already belong to a holder.
            prev = RoleChangeRequest.objects.filter(
                role=req.role, status="applied").order_by(
                "-applied_at", "-id").first()
            if prev is None or prev.action not in (
                    "remove_role", "remove_staff", "change"):
                lines = []
        _apply_counted_balances(outgoing, incoming, req.role, lines,
                                actor, note)
        if outgoing is not None and outgoing.pk != incoming.pk:
            transfer_pending_work(outgoing.pk, incoming.pk)
            _end_assignment(req.role, actor, req.reason, req)
            _set_user_role(outgoing, None)
            revoke_access(outgoing.pk)
        _start_assignment(req.role, incoming, actor, req.reason, req)
        _set_user_role(incoming, req.role)
        if incoming.status != "active":
            incoming.status = "active"
            incoming.save(update_fields=["status"])
        revoke_access(incoming.pk)
        return

    if req.action == "resolve_conflict":
        lines = _lines_as_dicts(req, role=req.role)
        _apply_counted_balances(None, incoming, req.role, lines, actor,
                                note)
        for duplicate in legacy_holders(req.role):
            if duplicate.pk != incoming.pk:
                transfer_pending_work(duplicate.pk, incoming.pk)
                _set_user_role(duplicate, None)
                revoke_access(duplicate.pk)
        _start_assignment(req.role, incoming, actor, req.reason, req)
        _set_user_role(incoming, req.role)
        revoke_access(incoming.pk)
        return

    if req.action == "swap":
        first_lines = _lines_as_dicts(req, role=req.role)
        second_lines = _lines_as_dicts(req, role=req.second_role)
        # Zero both personal custodies first, then credit each role's
        # approved balances to its new holder (the other person).
        _zero_personal_balances(outgoing, req.role, first_lines, actor,
                                note)
        _zero_personal_balances(second_outgoing, req.second_role,
                                second_lines, actor, note)
        _apply_counted_balances(None, second_outgoing, req.role,
                                first_lines, actor, note)
        _apply_counted_balances(None, outgoing, req.second_role,
                                second_lines, actor, note)
        transfer_pending_work(outgoing.pk, second_outgoing.pk)
        transfer_pending_work(second_outgoing.pk, outgoing.pk)
        _end_assignment(req.role, actor, req.reason, req)
        _end_assignment(req.second_role, actor, req.reason, req)
        _start_assignment(req.role, second_outgoing, actor, req.reason,
                          req)
        _start_assignment(req.second_role, outgoing, actor, req.reason,
                          req)
        _set_user_role(second_outgoing, req.role)
        _set_user_role(outgoing, req.second_role)
        revoke_access(outgoing.pk)
        revoke_access(second_outgoing.pk)
        return

    if req.action == "change":
        lines = _lines_as_dicts(req, role=req.role)
        _apply_counted_balances(outgoing, None, req.role, lines, actor,
                                note)
        _end_assignment(req.role, actor, req.reason, req)
        _start_assignment(req.second_role, outgoing, actor, req.reason,
                          req)
        _set_user_role(outgoing, req.second_role)
        revoke_access(outgoing.pk)
        return

    if req.action in ("remove_role", "remove_staff"):
        lines = _lines_as_dicts(req, role=req.role)
        _apply_counted_balances(outgoing, None, req.role, lines, actor,
                                note)
        _end_assignment(req.role, actor, req.reason, req)
        _set_user_role(outgoing, None)
        if req.action == "remove_staff":
            outgoing.status = "dismissed"
            outgoing.save(update_fields=["status"])
        revoke_access(outgoing.pk)
        return


def decide_request(req, data, actor, decision):
    if decision == "recount":
        if req.status != "pending_md_review":
            return err(409, "invalid_transition",
                       "Only a counted request can be sent back.")
        req.status = "recount_requested"
        req.decision_note = str(data.get("note")
                                or data.get("decision_note") or "")[:2000]
        req.decided_by_id = actor.pk
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "decision_note",
                                "decided_by_id", "decided_at",
                                "updated_at"])
        _audit(actor, "role_change_recount",
               f"MD sent role change {req.pk} back for recount", req.pk)
        _counter, _c = current_holder(_counter_role(req))
        if _counter is not None and _counter.pk != actor.pk:
            _notify(_counter, actor, "Recount needed",
                    f"Recount the {ROLE_TITLES.get(req.role, req.role)} "
                    "stock and money.",
                    f"api:role-change:{req.pk}")
        return ok(request_out(req, actor, "md"))
    if decision == "reject":
        if req.status in ("applied", "rejected"):
            return err(409, "invalid_transition",
                       "This request was already decided.")
        req.status = "rejected"
        req.decision_note = str(data.get("note")
                                or data.get("decision_note") or "")[:2000]
        req.decided_by_id = actor.pk
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "decision_note",
                                "decided_by_id", "decided_at",
                                "updated_at"])
        return ok(request_out(req, actor, "md"))
    # approve
    if req.status != "pending_md_review":
        return err(409, "count_required",
                   "The stock and cash count must be sent to the MD "
                   "before this change can be approved.")
    if req.role == "md" and req.action in ("remove_role", "remove_staff",
                                           "change"):
        return err(409, "md_never_empty",
                   "The MD role must never be left empty.")
    with transaction.atomic():
        _apply_request(req, actor)
        req.status = "applied"
        req.decided_by_id = actor.pk
        req.decided_at = timezone.now()
        req.applied_at = timezone.now()
        req.decision_note = str(data.get("note")
                                or data.get("decision_note") or "")[:2000]
        req.save(update_fields=["status", "decision_note",
                                "decided_by_id", "decided_at",
                                "applied_at", "updated_at"])
    _audit(actor, "role_change_applied",
           f"MD approved and applied role change {req.pk} "
           f"({req.action} {req.role})", req.pk)
    for uid in {req.outgoing_user_id, req.incoming_user_id,
                req.second_outgoing_user_id}:
        _notify(user_by_id(uid), actor, "Role changed",
                "Your factory role has changed. Sign in again.",
                f"api:role-change:{req.pk}")
    return ok(request_out(req, actor, "md"))



def _pending_ids(user_id):
    out = {}
    for label, statuses in PENDING_MODELS:
        model = apps.get_model(label)
        out[label] = list(model.objects.filter(
            recipient_id=user_id, status__in=statuses)
            .values_list("pk", flat=True))
    return out


def _balance_key(line):
    return "|".join(str(line.get(k) or "") for k in
                    ("balance_type", "material", "pack_size_kg"))


# ---------------------------------------------------------------- cover ----
_DASHBOARD_PATHS = {
    "md": "/api/v1/dashboards/md/",
    "gm": "/api/v1/dashboards/general-manager/",
    "raw_store": "/api/v1/dashboards/raw-store/",
    "production": "/api/v1/dashboards/production/",
    "finished_store": "/api/v1/dashboards/finished-store/",
    "sales_manager": "/api/v1/dashboards/sales-manager/",
}
_expiring = set()


def cover_assignment_for(user):
    if user is None:
        return None
    return RoleAssignment.objects.filter(
        user_id=user.pk, is_current=True, is_cover=True).first()


def expire_cover_if_due(user=None, assignment=None):
    """Lazy expiry: an until time in the past ends cover, returns
    balances/pending work and access to the holder, and audits it."""
    row = assignment
    if row is None and user is not None:
        row = cover_assignment_for(user)
    if row is None or not getattr(row, "cover_until", None):
        return None
    if row.cover_until > timezone.now() or row.pk in _expiring:
        return None
    _expiring.add(row.pk)
    try:
        actor = user_by_id(row.changed_by_id)
        if actor is None:
            holder, _c = current_holder("md")
            actor = holder or user_by_id(row.covers_user_id)
        result = end_cover(row.pk, actor, expired=True)
        return result
    finally:
        _expiring.discard(row.pk)


def cover_context(user):
    """Covering-staff dashboard entry data for session/home payloads."""
    if user is None:
        return None
    cached = getattr(user, "_cover_ctx_cache", "unset")
    if cached != "unset":
        return cached
    expire_cover_if_due(user)
    row = cover_assignment_for(user)
    if row is None:
        user._cover_ctx_cache = None
        return None
    holder = user_by_id(row.covers_user_id)
    own = holder_role(user)
    ctx = {
        "is_covering": True,
        "assignment_id": row.pk, "cover_assignment_id": row.pk,
        "covering_role": row.role, "cover_role": row.role,
        "covering_role_title": ROLE_TITLES.get(row.role, row.role),
        "role_title": ROLE_TITLES.get(row.role, row.role),
        "for_user_id": row.covers_user_id,
        "for_user_name": getattr(holder, "full_name", "") if holder else "",
        "covers_user_id": row.covers_user_id,
        "covers_user_name": getattr(holder, "full_name", "") if holder else "",
        "covering_staff_id": user.pk,
        "covering_staff_name": getattr(user, "full_name", "") or "",
        "vacant_role": row.covers_user_id is None,
        "role_vacant": row.covers_user_id is None,
        "holder_vacant": row.covers_user_id is None,
        "own_role": own,
        "own_role_title": ROLE_TITLES.get(own) if own else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "until": row.cover_until.isoformat() if row.cover_until else None,
        "cover_until": row.cover_until.isoformat() if row.cover_until else None,
        "dashboard_path": _DASHBOARD_PATHS.get(row.role),
        "dashboard_entry": {
            "role": row.role,
            "role_title": ROLE_TITLES.get(row.role, row.role),
            "path": _DASHBOARD_PATHS.get(row.role),
            "label": f"Covering {ROLE_TITLES.get(row.role, row.role)}"
                     + (f" for {holder.full_name}" if holder and holder.full_name else ""),
        },
        "reason": row.reason,
    }
    user._cover_ctx_cache = ctx
    return ctx


def start_cover(data, actor):
    role = normalize_role(data.get("role"), data.get("store_type"))
    cover_user = user_by_id(data.get("cover_staff_id")
                            or data.get("cover_user_id")
                            or data.get("staff_id") or data.get("user_id"))
    if not role:
        return err(422, "validation_failed", "Choose a permanent role.",
                   {"role": ["Unknown role."]})
    if role == "md":
        return err(422, "validation_failed",
                   "The Managing Director role cannot be covered.",
                   {"role": ["MD cannot be covered."]})
    _until_raw = (data.get("until") or data.get("cover_until")
                  or data.get("ends_at") or data.get("end_at"))
    cover_until = None
    if _until_raw:
        from django.utils.dateparse import parse_datetime, parse_date
        from datetime import datetime as _dt, time as _time
        cover_until = parse_datetime(str(_until_raw).replace("Z", "+00:00"))
        if cover_until is None:
            _d = parse_date(str(_until_raw)[:10])
            if _d is not None:
                cover_until = _dt.combine(_d, _time.max)
        if cover_until is None:
            return err(422, "validation_failed",
                       "Choose a valid cover end date/time.",
                       {"until": ["Use an ISO date or date/time."]})
        if timezone.is_naive(cover_until):
            cover_until = timezone.make_aware(cover_until)
        if cover_until <= timezone.now():
            return err(422, "validation_failed",
                       "Cover end must be in the future.",
                       {"until": ["Choose a future date/time."]})
    if cover_user is None or A.user_status(cover_user) != "active":
        return err(422, "validation_failed",
                   "Choose an existing active staff member to cover. "
                   "Cover never creates a new account.",
                   {"cover_staff_id": ["Choose existing staff."]})
    # Account-creation payloads are refused: cover is existing staff only.
    if any(data.get(k) for k in ("username", "full_name", "password",
                                 "new_staff", "create_staff")):
        return err(422, "validation_failed",
                   "Choose an existing staff member to cover. "
                   "Cover never creates a new account.",
                   {"cover_staff_id": ["Choose existing staff."]})
    sync_existing_assignments(actor)
    holder, conflicts = current_holder(role)
    if conflicts:
        return err(409, "role_conflict",
                   "Resolve duplicate holders before assigning cover.")
    # Sarah 2027-01-01: cover may be assigned for ANY role
    # (except MD), including a vacant role with no holder. The
    # cover then does that role's duties and holds its balances
    # under their own name until cover ends.
    vacant = holder is None
    if holder is not None and cover_user.pk == holder.pk:
        return err(409, "already_holder",
                   "The holder cannot cover their own role.")
    if holder_role(cover_user) == "md":
        return err(422, "validation_failed",
                   "The Managing Director cannot cover another role; "
                   "use View staff (act-as) instead.",
                   {"cover_staff_id": ["MD cannot cover."]})
    # Owner 2026-12-27: a permanent role holder CAN cover another role
    # and keeps their own role access while covering.
    if RoleAssignment.objects.filter(user_id=cover_user.pk,
                                     is_current=True,
                                     is_cover=True).exists():
        return err(409, "already_covering",
                   "This staff member is already covering a role.")
    if current_assignment(role, cover=True):
        return err(409, "cover_active",
                   "This role already has a temporary cover.")
    # Vacant: no holder balances to move; snapshot the cover
    # person's own lines in this role's context so ending cover
    # can tell their own balance from the covered role's.
    lines = expected_balances(holder or cover_user, role)
    # Snapshot cover person's own balances for the same personal lines
    # and pending work addressed to the holder, so ending cover can
    # return only the covered role's balances/work.
    own_lines = {}
    for line in lines:
        if line["balance_type"] in SHARED_TYPES:
            continue
        from .stage2 import _current_opening_value
        own_lines[_balance_key(line)] = str(_current_opening_value(
            cover_user, line["balance_type"], line.get("material") or "",
            dec(line.get("pack_size_kg"), Decimal("10")),
            role=holder_role(cover_user) or role))
    snapshot = {"own_role": holder_role(cover_user),
                "own_balances": own_lines, "vacant_role": vacant,
                "pending_ids": _pending_ids(holder.pk) if holder else {}}
    with transaction.atomic():
        assignment = _start_assignment(
            role, cover_user, actor,
            str(data.get("reason") or "Temporary cover")[:2000],
            cover=True,
            covers_user_id=holder.pk if holder else None)
        assignment.cover_snapshot = snapshot
        assignment.cover_until = cover_until
        assignment.save(update_fields=["cover_snapshot", "cover_until",
                                       "updated_at"])
        # Personal custody moves to the cover so they can work; shared
        # location stock stays. Records are made under cover's name.
        # Covered amount is ADDED to cover person's own balance for the
        # same line, never overwriting their permanent-role balance.
        if holder is not None:
            for line in lines:
                if line["balance_type"] in SHARED_TYPES:
                    continue
                counted = dec(line["expected_quantity"], Decimal("0"))
                own = dec(own_lines.get(_balance_key(line)),
                          Decimal("0"))
                line = dict(line, counted_quantity=counted)
                _set_balance(holder, line, Decimal("0"), actor,
                             f"Temporary cover {assignment.pk}")
                _set_balance(cover_user, line, own + counted, actor,
                             f"Temporary cover {assignment.pk}")
            transfer_pending_work(holder.pk, cover_user.pk)
            revoke_access(holder.pk)
        revoke_access(cover_user.pk)
    _audit(actor, "role_cover_started",
           f"{cover_user.full_name} covers {role}"
           + (f" for {holder.full_name}" if holder
              else " (vacant role)"), assignment.pk)
    _targets = [(cover_user, "You are covering a role",
                 f"You are covering {ROLE_TITLES.get(role, role)}"
                 + (f" for {holder.full_name}" if holder else "")
                 + ". Open that dashboard to do the duties.")]
    if holder is not None:
        _targets.append(
            (holder, "Cover assigned for your role",
             f"{cover_user.full_name} is covering your role. "
             "Your access to it is paused until cover ends."))
    for _target, _title, _body in _targets:
        _notify(_target, actor, _title, _body,
                f"api:roles-cover:{assignment.pk}")
    out = assignment_out(assignment)
    out["roles"] = effective_roles(cover_user)
    out["permanent_role"] = holder_role(cover_user)
    out["cover_role"] = role
    out["vacant_role"] = vacant
    out["role_vacant"] = vacant
    out["cover"] = cover_context(cover_user)
    out["cover_context"] = out["cover"]
    return ok(out, 201)


def end_cover(assignment_id, actor, expired=False):
    row = RoleAssignment.objects.filter(
        pk=assignment_id, is_current=True, is_cover=True).first() \
        if str(assignment_id).isdigit() else None
    if row is None:
        return err(404, "not_found", "Active cover not found.")
    cover_user = user_by_id(row.user_id)
    holder = user_by_id(row.covers_user_id)
    if holder is None and cover_user is not None:
        # Vacant-role cover: if a permanent holder has since been
        # assigned, the covered remainder returns to them; if the
        # role is still vacant there is nobody to return it to, so
        # balances/pending stay with the cover person who
        # physically holds them (never zeroed into nowhere).
        _now_holder, _conf = current_holder(row.role)
        if _now_holder is not None and _now_holder.pk != cover_user.pk:
            holder = _now_holder
    lines = expected_balances(cover_user, row.role) if cover_user else []
    snapshot = row.cover_snapshot or {}
    own_balances = snapshot.get("own_balances") or {}
    with transaction.atomic():
        if holder is not None:
            for line in lines:
                if line["balance_type"] in SHARED_TYPES:
                    continue
                current = dec(line["expected_quantity"], Decimal("0"))
                own = dec(own_balances.get(_balance_key(line)),
                          Decimal("0"))
                # Covered remainder = current above cover person's
                # own pre-cover balance; their own balance stays
                # with them. Total is preserved if merged balance
                # was spent down.
                keep = min(current, own)
                give_back = max(current - own, Decimal("0"))
                line = dict(line, counted_quantity=give_back)
                _set_balance(cover_user, line, keep, actor,
                             f"Temporary cover {row.pk} ended")
                _set_balance(holder, line, give_back, actor,
                             f"Temporary cover {row.pk} ended")
        if holder is not None and cover_user is not None:
            pending_ids = snapshot.get("pending_ids") or {}
            if pending_ids:
                # Return only work moved from the holder (still pending)
                # plus new pending work that can only belong to the
                # covered role; cover person's own-role pending stays.
                own_role = snapshot.get("own_role")
                role_by_model = {
                    "bag_stock.ProductionTransfer": {"production"},
                    "bag_stock.FinishedHandover": {"finished_store"},
                    "bag_stock.SalesGoodsHandover":
                        {"sales_manager", "gm", "md"},
                    "commerce.MoneyHandover": {"gm", "md"},
                }
                for label, statuses in PENDING_MODELS:
                    model = apps.get_model(label)
                    ids = pending_ids.get(label) or []
                    if ids:
                        model.objects.filter(
                            pk__in=ids, recipient_id=cover_user.pk,
                            status__in=statuses).update(
                            recipient_id=holder.pk)
                    possible = role_by_model.get(label, set())
                    if row.role in possible and own_role not in possible:
                        model.objects.filter(
                            recipient_id=cover_user.pk,
                            status__in=statuses,
                            created_at__gte=row.started_at).update(
                            recipient_id=holder.pk)
            elif not snapshot.get("vacant_role"):
                transfer_pending_work(cover_user.pk, holder.pk)
            else:
                # Vacant cover, holder assigned later: move only
                # pending work created during cover for this role.
                own_role = snapshot.get("own_role")
                role_by_model = {
                    "bag_stock.ProductionTransfer": {"production"},
                    "bag_stock.FinishedHandover": {"finished_store"},
                    "bag_stock.SalesGoodsHandover":
                        {"sales_manager", "gm", "md"},
                    "commerce.MoneyHandover": {"gm", "md"},
                }
                for label, statuses in PENDING_MODELS:
                    possible = role_by_model.get(label, set())
                    if row.role in possible and own_role not in possible:
                        apps.get_model(label).objects.filter(
                            recipient_id=cover_user.pk,
                            status__in=statuses,
                            created_at__gte=row.started_at).update(
                            recipient_id=holder.pk)
        row.is_current = False
        row.ended_at = timezone.now()
        row.save(update_fields=["is_current", "ended_at", "updated_at"])
        if holder is not None:
            revoke_access(holder.pk)
        if cover_user is not None:
            revoke_access(cover_user.pk)
    _audit(actor, "role_cover_expired" if expired else "role_cover_ended",
           f"Cover {'expired' if expired else 'ended'} for {row.role}: "
           f"{getattr(cover_user, 'full_name', '')} covered for "
           f"{getattr(holder, 'full_name', '')}", row.pk)
    for _target, _title, _body in (
            (cover_user, "Cover ended",
             f"Your cover of {ROLE_TITLES.get(row.role, row.role)} has ended."),
            (holder, "Your role access is back",
             "Cover has ended and your role access is restored.")):
        if _target is not None and (actor is None or _target.pk != actor.pk):
            _notify(_target, actor, _title, _body,
                    f"api:roles-cover:{row.pk}")
    out = assignment_out(row)
    if cover_user is not None:
        out["roles"] = effective_roles(cover_user)
        out["permanent_role"] = holder_role(cover_user)
    out["cover_role"] = None
    out["cover"] = None
    out["cover_context"] = None
    out["expired"] = expired
    out["vacant_role"] = row.covers_user_id is None
    out["role_vacant"] = row.covers_user_id is None
    return ok(out)


# -------------------------------------------------------------- handler ----
def handle_role_management(request, ep, user, role, params, data):
    path, method = ep["path"], ep["method"]
    # Pass-3 fallback spellings the app tries on 404; same handler,
    # same role checks as the canonical paths.
    path = {"/api/v1/staff/roles/": "/api/v1/roles/",
            "/api/v1/role-history/": "/api/v1/roles/history/",
            "/api/v1/role-counts/": "/api/v1/role-changes/",
            "/api/v1/role-counts/{id}/approve/":
                "/api/v1/role-changes/{id}/approve/",
            "/api/v1/role-counts/{id}/recount/":
                "/api/v1/role-changes/{id}/recount/"}.get(path, path)
    pid = params.get("id")
    if path == "/api/v1/roles/" and method == "GET":
        if role not in ("md", "gm"):
            return err(403, "forbidden_role",
                       "Role management is for the MD and GM.")
        return ok(roles_payload())
    if path == "/api/v1/roles/{code}/" and method == "DELETE":
        return err(409, "permanent_role",
                   "Permanent roles cannot be deleted.")
    if path == "/api/v1/roles/history/" and method == "GET":
        if role not in ("md", "gm"):
            return err(403, "forbidden_role",
                       "Role history is for the MD and GM.")
        sync_existing_assignments(user)
        qs = RoleAssignment.objects.all()
        wanted = request.GET.get("role")
        if wanted:
            qs = qs.filter(role=normalize_role(wanted) or wanted)
        return ok([assignment_out(r) for r in qs[:500]])
    if path == "/api/v1/role-changes/" and method == "POST":
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD can request a role change.")
        return create_request(data, user)
    if path == "/api/v1/role-changes/" and method == "GET":
        if role not in ("md", "gm"):
            return err(403, "forbidden_role",
                       "Role changes are for the MD and GM.")
        return ok([request_out(r, user, role)
                   for r in RoleChangeRequest.objects.all()[:200]])
    if path == "/api/v1/role-changes/{id}/" and method == "GET":
        if role not in ("md", "gm"):
            return err(403, "forbidden_role",
                       "Role changes are for the MD and GM.")
        req = RoleChangeRequest.objects.filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if req is None:
            return err(404, "not_found", "Role change not found.")
        return ok(request_out(req, user, role))
    if path.startswith("/api/v1/role-changes/{id}/"):
        req = RoleChangeRequest.objects.filter(pk=pid).first() \
            if str(pid).isdigit() else None
        if req is None:
            return err(404, "not_found", "Role change not found.")
        action = path.rstrip("/").split("/")[-1]
        if action == "count":
            return submit_count(req, data, user, role)
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD can approve, recount or reject.")
        if action in ("approve", "recount", "reject"):
            return decide_request(req, data, user, action)
    if path in ("/api/v1/roles/cover/me/", "/api/v1/cover/me/",
                "/api/v1/cover-context/") and method == "GET":
        ctx = cover_context(user)
        return ok({"cover": ctx, "cover_context": ctx,
                   "is_covering": ctx is not None,
                   "roles": effective_roles(user),
                   "permanent_role": holder_role(user)})
    if path == "/api/v1/roles/cover/" and method == "POST":
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD can assign temporary cover.")
        return start_cover(data, user)
    if path == "/api/v1/roles/cover/{id}/end/" and method == "POST":
        if role != "md":
            return err(403, "forbidden_role",
                       "Only the MD can end temporary cover.")
        return end_cover(pid, user)
    return err(404, "not_found", "Not found.")
