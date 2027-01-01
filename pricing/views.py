from django.shortcuts import render, redirect
from django.contrib import messages
from accounts.decimal_input import parse_decimal
from accounts.mixins import get_current_user, role_required
from audit.utils import log_action
from pricing.models import PriceConfig, CommissionConfig, SalesTarget, OperationalExpense
from finished_store.models import PRODUCT_SIZE_CHOICES, CHANNEL_CHOICES
from procurement.models import MATERIAL_CHOICES
from accounts.models import User
import datetime



import logging
_log=logging.getLogger(__name__)
def _notify(event,**kw):
    """Fire a notification; never fail the business action (log + swallow)."""
    try:
        from django.db import transaction
        from api_v1.notifications import notify_event
        with transaction.atomic():
            return notify_event(event,**kw)
    except Exception:
        _log.exception("notification failed: %s",event)
        return None

def _config_changed(user,reference,payload):
    # MD receipt: the MD who set it gets the confirmation (incl. set-cost).
    # Cost values are never put in the payload/body.
    from django.utils import timezone as _tz
    _notify('config_changed',actor=user,sender=user,receiver=user,extra_users=(user,),
            extra_roles=('md',),reference=reference,
            dedupe_suffix=f'set:{_tz.now().isoformat()}',payload=payload)

COMMISSION_CHANNEL_CHOICES = [
    ('sales_team', 'Sales Team'),
]


# ─────────────────────────────────────────────────────────────────────────────
# PRICE CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

@role_required('md')
def list_prices(request):
    user = get_current_user(request)
    prices = PriceConfig.objects.all().order_by('-effective_from', 'channel', 'material_type', 'product_size')
    
    from procurement.models import RawMaterialReceipt
    pending_costs = RawMaterialReceipt.objects.filter(cost_status='pending').order_by('-date', '-created_at')
    
    return render(request, 'pricing/list.html', {
        'current_user': user, 
        'prices': prices,
        'pending_costs': pending_costs,
    })


@role_required('md')
def new_price(request):
    user = get_current_user(request)
    error = None

    if request.method == 'POST':
        try:
            channel = request.POST.get('channel')
            material_type = request.POST.get('material_type')
            product_size = '10kg'
            price_per_unit = parse_decimal(request.POST.get('price_per_unit'), 'Price per pack', default=0)
            effective_from = request.POST.get('effective_from')
            notes = request.POST.get('notes', '').strip()

            if not channel or not material_type or price_per_unit <= 0 or not effective_from:
                error = 'All fields are required with valid values.'
            else:
                price = PriceConfig.objects.create(
                    channel=channel, material_type=material_type,
                    product_size=product_size, price_per_unit=price_per_unit,
                    effective_from=effective_from, created_by=user, notes=notes,
                )
                
                # A new price applies from its effective date to
                # NEW records only. It must never rewrite goods
                # already given out or sales already sold: direct
                # sales and Sales Manager collections keep the
                # price snapshot they were recorded at (Sarah
                # 2026-12-30). No existing record is touched here.
                _config_changed(user,f'pricing:price_config:{price.pk}',
                                {'kind':'price','channel':channel,'material':material_type,'product_size':product_size})
                log_action(request, user, 'pricing', 'SET_PRICE',
                           f'Price set for {material_type}: ₦{price_per_unit} per pack from {effective_from}. Existing records keep their recorded price.',
                           'PriceConfig', price.pk)
                
                msg = (f"Price saved: {material_type.title()} 10 kg pack "
                       f"({'sales manager' if channel == 'sales_manager' else 'warehouse' if channel == 'warehouse' else 'company direct sale'}) "
                       f"→ ₦{price_per_unit:,.2f} per pack from {effective_from}. "
                       "Sales and collections already recorded keep the "
                       "price they were recorded at.")
                messages.success(request, msg)
                
                return redirect('pricing:list')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'pricing/new_price.html', {
        'current_user': user, 'error': error,
        'today': datetime.date.today().isoformat(),
        'size_choices': PRODUCT_SIZE_CHOICES,
        'channel_choices': [
            ('sales_manager', 'Sales Manager'),
            ('company', 'Company Direct'),
            ('warehouse', 'Warehouse'),
        ],
        'material_choices': MATERIAL_CHOICES,
    })


# ─────────────────────────────────────────────────────────────────────────────
# COMMISSION CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

@role_required('md')
def list_commissions(request):
    user = get_current_user(request)
    configs = CommissionConfig.objects.all().order_by('-effective_from', 'channel', 'material_type', 'product_size')
    return render(request, 'pricing/commissions.html', {'current_user': user, 'configs': configs})


@role_required('md')
def new_commission(request):
    user = get_current_user(request)
    error = None

    if request.method == 'POST':
        try:
            channel = request.POST.get('channel')
            material_type = request.POST.get('material_type')
            product_size = '10kg'
            commission_pct = parse_decimal(request.POST.get('commission_pct'), 'Commission percentage', default=0)
            effective_from = request.POST.get('effective_from')
            notes = request.POST.get('notes', '').strip()

            if not channel or not material_type or commission_pct < 0 or commission_pct > 100 or not effective_from:
                error = 'All fields are required.'
            else:
                cfg = CommissionConfig.objects.create(
                    channel=channel, material_type=material_type,
                    product_size=product_size, commission_pct=commission_pct,
                    effective_from=effective_from, created_by=user, notes=notes,
                )
                _config_changed(user,f'pricing:commission_config:{cfg.pk}',
                                {'kind':'commission','channel':channel,'material':material_type,'product_size':product_size})
                log_action(request, user, 'pricing', 'SET_COMMISSION',
                           f'Commission set for {material_type}: {commission_pct}% from {effective_from}',
                           'CommissionConfig', cfg.pk)
                messages.success(request, f'Commission saved: {commission_pct}% for the sales team on {material_type.title()} 10 kg packs from {effective_from}.')
                return redirect('pricing:commissions')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'pricing/new_commission.html', {
        'current_user': user, 'error': error,
        'today': datetime.date.today().isoformat(),
        'size_choices': PRODUCT_SIZE_CHOICES,
        'channel_choices': COMMISSION_CHANNEL_CHOICES,
        'material_choices': MATERIAL_CHOICES,
    })


# ─────────────────────────────────────────────────────────────────────────────
# SALES TARGET CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

@role_required('md')
def list_targets(request):
    user = get_current_user(request)
    targets = SalesTarget.objects.all().order_by('-year', '-month', 'sales_manager__full_name')
    from api_v1.target_rewards import target_progress
    for t in targets:
        t.progress = target_progress(t)
    return render(request, 'pricing/targets.html', {'current_user': user, 'targets': targets})


@role_required('md')
def pay_target_reward(request, pk):
    """MD pays a hit target's reward (pending -> paid, MD only)."""
    from django.shortcuts import get_object_or_404
    from django.utils import timezone as _tz
    user = get_current_user(request)
    target = get_object_or_404(SalesTarget, pk=pk)
    if request.method == 'POST':
        from api_v1.target_rewards import target_progress
        if target.reward_status == 'paid':
            messages.error(request, 'This reward is already paid.')
        elif not target.reward_amount or target.reward_amount <= 0:
            messages.error(request, 'No reward amount is set on this target.')
        elif not target_progress(target)['target_hit']:
            messages.error(request, 'The target has not been hit in its period yet.')
        else:
            target.reward_status = 'paid'
            target.reward_paid_by = user
            target.reward_paid_at = _tz.now()
            if not target.target_hit_at:
                target.target_hit_at = target.reward_paid_at
            target.reward_note = request.POST.get('note', '').strip()[:300]
            target.save(update_fields=['reward_status', 'reward_paid_by',
                                       'reward_paid_at', 'target_hit_at',
                                       'reward_note'])
            _notify('target_reward_paid', actor=user, sender=user,
                    receiver=target.sales_manager,
                    extra_users=(target.sales_manager,), extra_roles=('md',),
                    reference=f'pricing:sales_target:{target.pk}',
                    dedupe_suffix='reward_paid',
                    payload={'target_id': target.pk})
            log_action(request, user, 'pricing', 'PAY_TARGET_REWARD',
                       f'Target reward paid: {target.sales_manager.full_name} '
                       f'₦{target.reward_amount}', 'SalesTarget', target.pk)
            messages.success(request, 'Target reward marked paid.')
    return redirect('pricing:targets')


@role_required('md')
def new_target(request):
    user = get_current_user(request)
    error = None
    sales_managers = User.objects.filter(role='sales_manager', status='active').order_by('full_name')

    if request.method == 'POST':
        try:
            sm_id = request.POST.get('sales_manager_id')
            material_type = request.POST.get('material_type')
            product_size = '10kg'
            target_type = request.POST.get('target_type', 'monthly')
            year = int(request.POST.get('year'))
            target_qty = int(request.POST.get('target_qty', 0) or 0)
            notes = request.POST.get('notes', '').strip()
            from decimal import Decimal as _D
            reward_amount = _D(request.POST.get('reward_amount') or '0')
            target_amount = request.POST.get('target_amount') or None
            period_start = request.POST.get('period_start') or None
            period_end = request.POST.get('period_end') or None

            month = None
            week = None
            if target_type == 'weekly':
                week = int(request.POST.get('week'))
            else:
                month = int(request.POST.get('month'))

            sm = User.objects.get(pk=sm_id, role='sales_manager')
            if target_qty <= 0 and not target_amount:
                error = 'Set a target quantity or a target amount.'
            elif reward_amount < 0:
                error = 'Reward amount cannot be negative.'
            elif bool(period_start) != bool(period_end):
                error = 'Set both period start and period end, or neither.'
            else:
                obj, created = SalesTarget.objects.update_or_create(
                    sales_manager=sm, material_type=material_type,
                    product_size=product_size, month=month, year=year,
                    week=week, target_type=target_type,
                    defaults={'target_qty': target_qty, 'created_by': user, 'notes': notes,
                              'reward_amount': reward_amount,
                              'target_amount': target_amount,
                              'period_start': period_start,
                              'period_end': period_end},
                )
                _config_changed(user,f'pricing:sales_target:{obj.pk}',
                                {'kind':'target','sales_manager_id':sm.pk,'target_qty':target_qty})
                from django.utils import timezone as _tz
                _notify('target_progress',actor=user,sender=user,receiver=sm,extra_users=(sm,),
                        reference=f'pricing:sales_target:{obj.pk}',
                        dedupe_suffix=f'set:{_tz.now().isoformat()}',
                        payload={'target_qty':target_qty,'material':material_type,'target_type':target_type,
                                 'month':month,'week':week,'year':year})
                log_action(request, user, 'pricing', 'SET_TARGET',
                           f'Target: {sm.full_name} | {material_type} | {target_type} {week or month}/{year} = {target_qty} packs',
                           'SalesTarget', obj.pk)
                messages.success(request, f'Target {"updated" if not created else "set"}: {sm.full_name} → {target_qty} packs of {material_type.title()} (10 kg) for {target_type} {week or month}/{year}.')
                return redirect('pricing:targets')
        except Exception as e:
            error = f'Error: {str(e)}'

    now = datetime.date.today()
    current_week = now.isocalendar()[1]
    return render(request, 'pricing/new_target.html', {
        'current_user': user, 'error': error,
        'sales_managers': sales_managers,
        'size_choices': PRODUCT_SIZE_CHOICES,
        'material_choices': MATERIAL_CHOICES,
        'current_month': now.month,
        'current_year': now.year,
        'current_week': current_week,
    })


# ─────────────────────────────────────────────────────────────────────────────
# OPERATIONAL EXPENSES
# ─────────────────────────────────────────────────────────────────────────────

@role_required('md')
def list_expenses(request):
    # Expenses are MD-only (Sarah 2026-12-30): the GM sees no expense
    # screen, button or figures anywhere, web or app.
    user = get_current_user(request)
    expenses = OperationalExpense.objects.all().order_by('-date', '-created_at')
    from django.db.models import Sum
    # Same basis as Financial Performance: rejected expenses never count.
    total_expenses = expenses.exclude(status='rejected').aggregate(t=Sum('amount'))['t'] or 0
    return render(request, 'pricing/expenses.html', {
        'current_user': user,
        'expenses': expenses,
        'total_expenses': total_expenses,
    })


@role_required('md')
def new_expense(request):
    """Only the Managing Director records expenses, and each one is
    complete as soon as it is saved -- no approval step, and a photo
    is optional evidence at any amount, never required."""
    user = get_current_user(request)
    error = None

    if request.method == 'POST':
        try:
            date_val = request.POST.get('date')
            description = request.POST.get('description', '').strip()
            amount = parse_decimal(request.POST.get('amount'), 'Expense amount', default=0)
            notes = request.POST.get('notes', '').strip()

            if not date_val or not description or amount <= 0:
                error = 'Please fill in all required fields with valid values.'
            else:
                attachment_id = ''
                photo = request.FILES.get('photo')
                if photo:
                    from api_v1.models import Attachment
                    att = Attachment.objects.create(
                        file=photo, filename=getattr(photo, 'name', ''),
                        content_type=getattr(photo, 'content_type', ''),
                        size_bytes=getattr(photo, 'size', 0) or 0,
                        owner_id=user.pk)
                    attachment_id = str(att.pk)
                exp = OperationalExpense.objects.create(
                    date=date_val,
                    description=description,
                    amount=amount,
                    notes=notes,
                    recorded_by=user,
                    status='approved',
                    attachment_id=attachment_id,
                )
                log_action(request, user, 'pricing', 'NEW_EXPENSE',
                           f'Recorded expense: {description} | \u20a6{amount:,.0f}',
                           'OperationalExpense', exp.pk)
                messages.success(request, f'Expense recorded: {description} — \u20a6{amount:,.0f}')
                return redirect('pricing:expenses')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'pricing/new_expense.html', {
        'current_user': user,
        'error': error,
        'today': datetime.date.today().isoformat(),
    })


# ─────────────────────────────────────────────────────────────────────────────
# PACKAGING & MATERIAL COSTS (CONSTANT EXPENSES)
# ─────────────────────────────────────────────────────────────────────────────

@role_required('md')
def list_packaging_costs(request):
    user = get_current_user(request)
    from pricing.models import PackagingCostConfig, CleaningCostConfig, LabourCostConfig
    packaging_costs = PackagingCostConfig.objects.all().order_by('-effective_from')
    cleaning_costs = CleaningCostConfig.objects.all().order_by('-effective_from', 'material_type')
    labour_costs = LabourCostConfig.objects.all().order_by('-effective_from')
    return render(request, 'pricing/packaging_list.html', {
        'current_user': user,
        'costs': packaging_costs,
        'cleaning_costs': cleaning_costs,
        'labour_costs': labour_costs,
    })


@role_required('md')
def new_packaging_cost(request):
    user = get_current_user(request)
    from pricing.models import PackagingCostConfig
    error = None

    if request.method == 'POST':
        try:
            # Empty sack and nylon set/edited independently: a
            # blank field keeps its current value, never zero.
            _sack_raw = request.POST.get('cost_per_sack')
            _nylon_raw = request.POST.get('nylon_cost_per_piece')
            _current = PackagingCostConfig.get_active_config(
                datetime.date.today())
            cost_per_sack = parse_decimal(
                _sack_raw, 'Packaging cost per pack',
                default=_current.cost_per_sack if _current else 0) \
                if _sack_raw not in (None, '') else (
                    _current.cost_per_sack if _current else 0)
            nylon_cost_per_piece = parse_decimal(
                _nylon_raw, 'Nylon cost per pack',
                default=_current.nylon_cost_per_piece
                if _current else 0) \
                if _nylon_raw not in (None, '') else (
                    _current.nylon_cost_per_piece if _current else 0)
            effective_from = request.POST.get('effective_from')
            notes = request.POST.get('notes', '').strip()

            if _sack_raw in (None, '') and _nylon_raw in (None, ''):
                error = 'Enter the empty sack cost or the nylon cost.'
            elif not effective_from:
                error = 'Effective date is required.'
            else:
                cost = PackagingCostConfig.objects.create(
                    cost_per_sack=cost_per_sack,
                    nylon_cost_per_piece=nylon_cost_per_piece,
                    effective_from=effective_from,
                    created_by=user,
                    notes=notes,
                )
                _config_changed(user,f'pricing:packaging_cost:{cost.pk}',{'kind':'packaging_cost'})
                log_action(request, user, 'pricing', 'SET_PACKAGING_COST',
                           f'Set packaging costs: per pack=₦{cost_per_sack}, nylon per pack=₦{nylon_cost_per_piece}',
                           'PackagingCostConfig', cost.pk)

                # New cost, new records only: existing batches
                # keep their recorded cost snapshot.
                messages.success(request, f'Global packaging costs updated from {effective_from}.')
                return redirect('pricing:packaging_costs')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'pricing/new_packaging_cost.html', {
        'current_user': user,
        'error': error,
        'today': datetime.date.today().isoformat(),
    })


@role_required('md')
def new_cleaning_cost(request):
    user = get_current_user(request)
    from pricing.models import CleaningCostConfig
    from procurement.models import MATERIAL_CHOICES
    error = None

    if request.method == 'POST':
        try:
            material_type = request.POST.get('material_type')
            cleaning_cost_per_bag = parse_decimal(request.POST.get('cleaning_cost_per_bag'), 'Cleaning cost per bag', default=0)
            effective_from = request.POST.get('effective_from')
            notes = request.POST.get('notes', '').strip()

            if not effective_from:
                error = 'Effective date is required.'
            else:
                # One cleaner cost per bag, set independently of
                # labour (Sarah 2027-01-01): written to the same
                # rate history the app reads, legacy rows for both
                # materials kept in step.
                from django.utils import timezone as _tz
                from api_v1.models import LabourRate
                LabourRate.objects.create(
                    cleaner_per_bag=cleaning_cost_per_bag,
                    effective_at=_tz.now(), created_by_id=user.pk,
                    created_by_name=user.full_name or '')
                cost = None
                for _mat in ('maize', 'wheat'):
                    cost = CleaningCostConfig.objects.create(
                        material_type=_mat,
                        cleaning_cost_per_bag=cleaning_cost_per_bag,
                        effective_from=effective_from,
                        created_by=user,
                        notes=notes,
                    )
                _config_changed(user,f'pricing:cleaning_cost:{cost.pk}',
                                {'kind':'cleaning_cost'})
                log_action(request, user, 'pricing', 'SET_CLEANING_COST',
                           f'Set cleaner cost per bag: ₦{cleaning_cost_per_bag}',
                           'CleaningCostConfig', cost.pk)

                # New cost, new records only: existing issuances
                # keep the cost snapshot they were recorded at.
                messages.success(request, f'Cleaner cost updated from {effective_from}. Labour cost unchanged.')
                return redirect('pricing:packaging_costs')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'pricing/new_cleaning_cost.html', {
        'current_user': user,
        'error': error,
        'material_choices': MATERIAL_CHOICES,
        'today': datetime.date.today().isoformat(),
    })


@role_required('md')
def new_labour_cost(request):
    user = get_current_user(request)
    from pricing.models import LabourCostConfig
    from sales.models import SalesResult, DirectSalePayment
    error = None

    if request.method == 'POST':
        try:
            labour_cost_per_sack = parse_decimal(request.POST.get('labour_cost_per_sack'), 'Labour cost per pack', default=0)
            effective_from = request.POST.get('effective_from')
            notes = request.POST.get('notes', '').strip()

            if not effective_from:
                error = 'Effective date is required.'
            else:
                cost = LabourCostConfig.objects.create(
                    labour_cost_per_sack=labour_cost_per_sack,
                    effective_from=effective_from,
                    created_by=user,
                    notes=notes,
                )
                # Same rate history the app reads; labour alone,
                # cleaner untouched (Sarah 2027-01-01).
                from django.utils import timezone as _tz
                from api_v1.models import LabourRate
                LabourRate.objects.create(
                    labour_per_bag=labour_cost_per_sack,
                    effective_at=_tz.now(), created_by_id=user.pk,
                    created_by_name=user.full_name or '')
                
                # New cost, new records only: existing milling
                # records keep their recorded cost snapshot.

                _config_changed(user,f'pricing:labour_cost:{cost.pk}',{'kind':'labour_cost'})
                log_action(request, user, 'pricing', 'SET_LABOUR_COST',
                           f'Set labour cost per pack: ₦{labour_cost_per_sack}. Existing records keep their recorded cost.',
                           'LabourCostConfig', cost.pk)
                
                msg = (f'General labour cost updated from {effective_from}. '
                       'Existing milling records keep their recorded cost.')
                messages.success(request, msg)
                return redirect('pricing:packaging_costs')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'pricing/new_labour_cost.html', {
        'current_user': user,
        'error': error,
        'today': datetime.date.today().isoformat(),
    })

