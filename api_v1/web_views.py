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

from .models import ApiRecord, CommissionStatementRecord, Device, RefreshTokenRecord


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
        "expenses_pending": Expense.objects.filter(status="pending").order_by("-date")[:50],
        "direct_pending": Direct.objects.filter(status="pending_md").order_by("-date")[:50],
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
            messages.success(request, "Target reward marked paid.")
        else:
            messages.error(request, "That reward is not payable yet.")
    elif action in ("expense_approve", "expense_reject"):
        Expense = apps.get_model("pricing", "OperationalExpense")
        obj = Expense.objects.filter(pk=pk, status="pending").first()
        if obj and obj.recorded_by_id == user.pk:
            messages.error(request, "You recorded this expense; the other of MD/GM must decide it.")
        elif obj:
            obj.status = "approved" if action == "expense_approve" else "rejected"
            obj.decided_by_id = user.pk; obj.decided_at = timezone.now()
            obj.decision_note = note; obj.save()
            messages.success(request, f"Expense {obj.pk} {obj.status}.")
    elif action in ("direct_confirm", "direct_reject") and role == "md":
        Direct = apps.get_model("sales", "DirectSalePayment")
        obj = Direct.objects.filter(pk=pk, status="pending_md").first()
        if obj:
            obj.status = "confirmed" if action == "direct_confirm" else "rejected"
            obj.confirmed_by_id = user.pk; obj.confirmed_at = timezone.now()
            obj.md_notes = note; obj.save()
            messages.success(request, f"Direct sale {obj.pk} {obj.status}.")
    elif action == "warehouse_reject" and role == "gm":
        Delivery = apps.get_model("finished_store", "WarehouseDelivery")
        obj = Delivery.objects.filter(pk=pk, status="pending").first()
        if obj:
            obj.status = "rejected"; obj.confirmed_at = timezone.now()
            obj.confirm_note = note; obj.confirmed_by_name = user.full_name
            obj.save()
            messages.success(request, f"Warehouse delivery {obj.pk} rejected.")
    elif action in ("adjustment_approve", "adjustment_reject") and role == "md":
        rec = ApiRecord.objects.filter(kind="stock-adjustments", pk=pk).first()
        if rec and rec.status in ("recorded", "pending", "needs_review"):
            rec.status = "approved" if action == "adjustment_approve" else "rejected"
            rec.save(update_fields=["status", "updated_at"])
            messages.success(request, f"Stock adjustment {rec.pk} {rec.status}.")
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
