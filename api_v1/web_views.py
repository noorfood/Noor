"""Website parity pages (v2): decisions module.

One role-gated page in the existing sunflower/blue rebuild brand covering
the new functions that need web parity: target-reward payments
(commission is retained at sale, nothing to approve/pay),
expense decisions, direct-sale MD confirm/reject, warehouse reject,
stock adjustments, and device sign-out. Session auth matches the rest
of the website (request.session['user_id'] / ['user_role']).
"""
from django.apps import apps
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils import timezone

from .models import ApiRecord, Device, RefreshTokenRecord


def _notify(event, **kw):
    try:
        from django.db import transaction
        from .notifications import notify_event
        with transaction.atomic():
            return notify_event(event, **kw)
    except Exception:
        return None


def _user_by_id(uid):
    if not uid:
        return None
    User = apps.get_model("accounts", "User")
    return User.objects.filter(pk=uid).first()


def _current_user(request):
    uid = request.session.get("user_id")
    if not uid:
        return None
    User = apps.get_model("accounts", "User")
    user = User.objects.filter(pk=uid, status="active").first()
    return user


def _role(user):
    from .auth import role_of
    return role_of(user) if user else None


def decisions_home(request):
    user = _current_user(request)
    if user is None:
        return redirect("login")
    role = _role(user)
    if role not in ("md", "gm"):
        return render(request, "rebuild/access_denied.html", status=403)

    if request.method == "POST":
        _handle_post(request, user, role)
        return redirect("decisions_home")

    Expense = apps.get_model("pricing", "OperationalExpense")
    Direct = apps.get_model("sales", "DirectSalePayment")
    Delivery = apps.get_model("finished_store", "WarehouseDelivery")
    Target = apps.get_model("pricing", "SalesTarget")
    from .target_rewards import target_progress
    rewards = []
    for t in Target.objects.filter(reward_status="pending",
                                   reward_amount__gt=0).order_by("-id")[:50]:
        t.progress = target_progress(t)
        if t.progress["target_hit"]:
            rewards.append(t)
    context = {
        "role": role,
        "target_rewards_pending": rewards,
        # MD decides expenses/direct sales; GM sees his own records.
        # GM verifies warehouse deliveries; MD keeps oversight.
        "expenses_pending": (Expense.objects.filter(status="pending")
                             if role == "md" else
                             Expense.objects.filter(status="pending",
                                                    recorded_by_id=user.pk)
                             ).order_by("-date")[:50],
        "direct_pending": (Direct.objects.filter(status="pending_md")
                           if role == "md" else
                           Direct.objects.filter(status="pending_md",
                                                 recorded_by_id=user.pk)
                           ).order_by("-date")[:50],
        "warehouse_pending": Delivery.objects.filter(status="pending").order_by("-date")[:50],
        "stock_adjustments": ApiRecord.objects.filter(
            kind="stock-adjustments",
            status__in=("recorded", "pending", "needs_review"))[:50],
        "my_devices": Device.objects.filter(user_id=user.pk).order_by("-last_seen_at")[:20],
    }
    return render(request, "rebuild/decisions.html", context)


def _handle_post(request, user, role):
    action = request.POST.get("action", "")
    pk = request.POST.get("id", "")
    note = request.POST.get("note", "")[:300]
    if not str(pk).isdigit():
        messages.error(request, "Missing record.")
        return

    if action in ("commission_approve", "commission_reject", "commission_pay"):
        messages.error(request, "Commission is retained by the seller at "
                                "the moment of sale. There is nothing to "
                                "approve or pay.")
    elif action == "target_reward_pay" and role == "md":
        Target = apps.get_model("pricing", "SalesTarget")
        from .target_rewards import target_progress
        target = Target.objects.filter(pk=pk, reward_status="pending").first()
        if target and target.reward_amount > 0 and \
                target_progress(target)["target_hit"]:
            target.reward_status = "paid"
            target.reward_paid_by_id = user.pk
            target.reward_paid_at = timezone.now()
            if not target.target_hit_at:
                target.target_hit_at = target.reward_paid_at
            target.reward_note = note
            target.save(update_fields=["reward_status", "reward_paid_by",
                                       "reward_paid_at", "target_hit_at",
                                       "reward_note"])
            seller = _user_by_id(target.sales_manager_id)
            _notify("target_reward_paid", actor=user, sender=user,
                    receiver=seller,
                    extra_users=(seller,) if seller else (),
                    reference=f"pricing:sales_target:{target.pk}",
                    dedupe_suffix="reward_paid",
                    payload={"resource": "targets", "record_id": target.pk})
            messages.success(request, "Target reward marked paid.")
        else:
            messages.error(request, "That reward is not payable yet.")
    elif action in ("expense_approve", "expense_reject"):
        if role != "md":
            messages.error(request, "Only the MD decides expenses.")
            return
        Expense = apps.get_model("pricing", "OperationalExpense")
        obj = Expense.objects.filter(pk=pk, status="pending").first()
        if obj:
            obj.status = "approved" if action == "expense_approve" else "rejected"
            obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
            obj.decision_note = note; obj.save()
            sender = _user_by_id(obj.recorded_by_id)
            _notify("expense_decided", actor=user, sender=sender,
                    receiver=sender,
                    extra_users=(sender,) if sender else (),
                    reference=f"api:expenses:{obj.pk}",
                    dedupe_suffix=f"decision:{obj.status}",
                    payload={"resource": "expenses", "record_id": obj.pk,
                             "decision": obj.status})
            messages.success(request, f"Expense {obj.status}.")
        else:
            messages.error(request, "That expense is not waiting.")
    elif action in ("direct_confirm", "direct_reject") and role == "md":
        Direct = apps.get_model("sales", "DirectSalePayment")
        obj = Direct.objects.filter(pk=pk, status="pending_md").first()
        if obj:
            obj.status = "confirmed" if action == "direct_confirm" else "rejected"
            obj.confirmed_by_id = user.pk; obj.confirmed_at = timezone.now()
            obj.md_notes = note; obj.save()
            sender = _user_by_id(obj.recorded_by_id)
            _notify("direct_sale_decided", actor=user, sender=sender,
                    receiver=sender,
                    extra_users=(sender,) if sender else (),
                    reference=f"api:direct-sales:{obj.pk}",
                    dedupe_suffix=f"decision:{obj.status}",
                    payload={"resource": "direct-sales", "record_id": obj.pk,
                             "decision": obj.status})
            messages.success(request, f"Direct sale {obj.status}.")
    elif action == "warehouse_reject" and role == "gm":
        if not note.strip():
            messages.error(request, "Write the reason for rejecting.")
            return
        Delivery = apps.get_model("finished_store", "WarehouseDelivery")
        obj = Delivery.objects.filter(pk=pk, status="pending").first()
        if obj:
            obj.status = "rejected"; obj.confirmed_at = timezone.now()
            obj.confirm_note = note; obj.confirmed_by_name = user.full_name
            obj.save()
            sender = _user_by_id(obj.recorded_by_id)
            _notify("warehouse_not_verified", actor=user, sender=sender,
                    receiver=sender,
                    extra_users=(sender,) if sender else (),
                    reference=f"api:warehouse-deliveries:{obj.pk}",
                    dedupe_suffix="rejected",
                    payload={"resource": "warehouse-deliveries",
                             "record_id": obj.pk, "action": "reject"})
            messages.success(request, "Warehouse delivery rejected.")
        else:
            messages.error(request, "That delivery is not waiting.")
    elif action in ("adjustment_approve", "adjustment_reject") and role == "md":
        rec = ApiRecord.objects.filter(kind="stock-adjustments", pk=pk).first()
        if rec and rec.status in ("recorded", "pending", "needs_review"):
            rec.status = "approved" if action == "adjustment_approve" else "rejected"
            rec.save(update_fields=["status", "updated_at"])
            owner = _user_by_id(rec.owner_id)
            _notify("stock_adjustment_decided", actor=user, sender=owner,
                    receiver=owner,
                    extra_users=(owner,) if owner else (),
                    reference=f"api:stock-adjustments:{rec.pk}",
                    dedupe_suffix=f"decision:{rec.status}",
                    payload={"resource": "stock-adjustments",
                             "record_id": rec.pk, "decision": rec.status})
            messages.success(request, f"Stock adjustment {rec.status}.")
    elif action == "device_revoke":
        dev = Device.objects.filter(pk=pk, user_id=user.pk).first()
        if dev:
            dev.is_active = False; dev.push_token = ""; dev.public_key = ""
            dev.save(update_fields=["is_active", "push_token", "public_key", "last_seen_at"])
            RefreshTokenRecord.objects.filter(
                user_id=user.pk, device_id=dev.device_id,
                revoked_at__isnull=True).update(revoked_at=timezone.now())
            messages.success(request, "Device signed out.")
    else:
        messages.error(request, "That action is not allowed for your role.")
