from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db.models import Sum
from accounts.decimal_input import parse_decimal
from accounts.mixins import get_current_user, role_required, store_type_required
from accounts.models import User
from decimal import Decimal
from audit.utils import log_action
from procurement.models import RawMaterialReceipt, RawMaterialIssuance, CleaningLossConfig
import datetime


def _get_raw_store_balance(material_type):
    """Raw bags on hand: the one custody balance (BagPosition
    raw_store, as stock_by_location shows it). The old receipts-minus-
    issuances sum diverged after opening balances/corrections and is
    no longer a balance anywhere on the website."""
    from bag_stock.models import BagPosition
    row = BagPosition.objects.filter(
        material=material_type, location='raw_store').first()
    return row.bags if row else 0


@role_required('store_officer', 'manager', md_read='Procurement Officer or General Manager')
@store_type_required('raw')
def dashboard(request):
    user = get_current_user(request)
    f_from = request.GET.get('date_from', '')
    f_to   = request.GET.get('date_to', '')
    
    from audit.models import AuditLog
    today = datetime.date.today()
    today_activities = AuditLog.objects.filter(user_id=user.pk, timestamp__date=today).order_by('-timestamp')
    
    receipts_qs = RawMaterialReceipt.objects.all()
    issuances_qs = RawMaterialIssuance.objects.all()
    
    if f_from:
        receipts_qs = receipts_qs.filter(date__gte=f_from)
        issuances_qs = issuances_qs.filter(date__gte=f_from)
    if f_to:
        receipts_qs = receipts_qs.filter(date__lte=f_to)
        issuances_qs = issuances_qs.filter(date__lte=f_to)

    p_rec_m = receipts_qs.filter(material_type='maize').aggregate(t=Sum('num_bags'))['t'] or 0
    p_rec_w = receipts_qs.filter(material_type='wheat').aggregate(t=Sum('num_bags'))['t'] or 0
    p_iss_m = issuances_qs.filter(material_type='maize').aggregate(t=Sum('num_bags_issued'))['t'] or 0
    p_iss_w = issuances_qs.filter(material_type='wheat').aggregate(t=Sum('num_bags_issued'))['t'] or 0

    recent_receipts = RawMaterialReceipt.objects.filter(received_by=user).order_by('-date', '-created_at')[:10] if user.is_store_officer else RawMaterialReceipt.objects.all().order_by('-date', '-created_at')[:20]
    balance_maize = _get_raw_store_balance('maize')
    balance_wheat = _get_raw_store_balance('wheat')
    pending_costs = RawMaterialReceipt.objects.filter(cost_status='pending').count() if user.role == 'md' else 0
    
    return render(request, 'procurement/dashboard.html', {
        'current_user': user, 'receipts': recent_receipts,
        'balance_maize': balance_maize, 'balance_wheat': balance_wheat,
        'p_rec_m': p_rec_m, 'p_rec_w': p_rec_w,
        'p_iss_m': p_iss_m, 'p_iss_w': p_iss_w,
        'pending_costs': pending_costs,
        'today_activities': today_activities,
        'f_from': f_from, 'f_to': f_to,
        'today_str': today.isoformat(),
    })


@role_required('store_officer', 'manager', md_read='Procurement Officer or General Manager')
@store_type_required('raw')
def receive_raw(request):
    from django.db import IntegrityError, transaction
    from accounts.mixins import forbidden_response
    from django.utils import timezone
    from .forms import RawReceiptForm
    from bag_stock.models import RawReceiptSubmission
    user = get_current_user(request)
    if user is None:
        return redirect('login')
    if request.session.get('impersonate_id') or user.status!='active' or not (user.role in ('manager','md') or (user.role=='store_officer' and user.store_type=='raw')):
        return forbidden_response(request)
    form = RawReceiptForm(request.POST if request.method == 'POST' else None, initial={'date': timezone.localdate()})
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                receipt = form.save(commit=False)
                receipt.received_by = user
                receipt.is_locked = True
                receipt.cost_status = 'pending'
                receipt.save()
                RawReceiptSubmission.objects.create(request_key=form.cleaned_data['request_key'],receipt=receipt)
                from bag_stock.services import post_receipt
                post_receipt(receipt, user)
                log_action(request, user, 'procurement', 'RECEIVE_RAW',
                           f'Received {receipt.num_bags} bags of {receipt.material_type} from {receipt.supplier}',
                           'RawMaterialReceipt', receipt.pk)
            balance_now = _get_raw_store_balance(receipt.material_type)
            messages.success(request, f'Receipt #{receipt.pk} saved. {receipt.num_bags} bags of {receipt.material_type} received. Raw store {receipt.material_type} balance now: {balance_now} bags.')
            return redirect('procurement:receive')
        except IntegrityError:
            if not RawReceiptSubmission.objects.filter(request_key=form.cleaned_data['request_key']).exists():raise
            form.add_error(None, 'This submission was already recorded. Check the records before trying again.')
    return render(request, 'rebuild/receive_raw.html', {'current_user': user, 'form': form})


@role_required('store_officer', 'manager', md_read='Procurement Officer or General Manager')
@store_type_required('raw')
def issue_raw(request):
    user = get_current_user(request)
    receipts = RawMaterialReceipt.objects.filter(received_by=user).order_by('-date', '-created_at') if user.is_store_officer else RawMaterialReceipt.objects.all().order_by('-date', '-created_at')
    error = None
    balance_maize = _get_raw_store_balance('maize')
    balance_wheat = _get_raw_store_balance('wheat')

    if request.method == 'POST':
        try:
            date_val = request.POST.get('date')
            material_type = request.POST.get('material_type')
            num_bags_issued = int(request.POST.get('num_bags_issued', 0))
            issued_to_name = request.POST.get('issued_to', '').strip()
            notes = request.POST.get('notes', '').strip()

            if not date_val or not material_type or num_bags_issued <= 0 or not issued_to_name:
                error = 'Please fill in all required fields.'
            else:
                balance = _get_raw_store_balance(material_type)
                if num_bags_issued > balance:
                    error = f'Not enough stock. Current {material_type} balance: {balance} bags.'
                else:
                    issuance = RawMaterialIssuance.objects.create(
                        date=date_val,
                        receipt=None,  # No longer tied to a specific receipt
                        material_type=material_type,
                        num_bags_issued=num_bags_issued,
                        issued_to=issued_to_name,
                        issued_by=user,
                        notes=notes,
                        is_locked=True,
                    )

                    # Automated Operational Expense: Cleaning Fee
                    try:
                        from pricing.models import CleaningCostConfig, OperationalExpense
                        cost_config = CleaningCostConfig.get_active_config(material_type, date_val)
                        if cost_config and cost_config.cleaning_cost_per_bag > 0:
                            cleaning_amt = Decimal(cost_config.cleaning_cost_per_bag) * num_bags_issued
                            OperationalExpense.objects.create(
                                date=date_val,
                                description=f"Automated: Cleaning Fee for {num_bags_issued} bags of {material_type.title()}",
                                amount=cleaning_amt,
                                notes=f"Generated from Raw Issuance #{issuance.pk} to {issued_to_name}",
                                recorded_by=user
                            )
                    except Exception as exp_err:
                        print(f"Failed to record auto-expense: {str(exp_err)}")

                    log_action(request, user, 'procurement', 'ISSUE_RAW',
                               f'Issued {num_bags_issued} bags of {material_type} to {issued_to_name}',
                               'RawMaterialIssuance', issuance.pk)
                    messages.success(request, f'Issuance #{issuance.pk} saved. {num_bags_issued} bags of {material_type} issued to {issued_to_name}. Remaining: {balance - num_bags_issued} bags.')
                    return redirect('procurement:list')
        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'procurement/issue_raw.html', {
        'current_user': user, 'receipts': receipts,
        'error': error, 'today': datetime.date.today().isoformat(),
        'balance_maize': balance_maize, 'balance_wheat': balance_wheat,
    })


@role_required('store_officer', 'manager', 'md')
@store_type_required('raw')
def list_records(request):
    user = get_current_user(request)
    f_from = request.GET.get('date_from', '')
    f_to   = request.GET.get('date_to', '')
    
    receipts = RawMaterialReceipt.objects.all()
    issuances = RawMaterialIssuance.objects.all()

    if f_from:
        receipts = receipts.filter(date__gte=f_from)
        issuances = issuances.filter(date__gte=f_from)
    if f_to:
        receipts = receipts.filter(date__lte=f_to)
        issuances = issuances.filter(date__lte=f_to)

    p_rec_m = receipts.filter(material_type='maize').aggregate(t=Sum('num_bags'))['t'] or 0
    p_rec_w = receipts.filter(material_type='wheat').aggregate(t=Sum('num_bags'))['t'] or 0
    p_iss_m = issuances.filter(material_type='maize').aggregate(t=Sum('num_bags_issued'))['t'] or 0
    p_iss_w = issuances.filter(material_type='wheat').aggregate(t=Sum('num_bags_issued'))['t'] or 0

    if user.is_store_officer:
        receipts = receipts.filter(received_by=user)
        issuances = issuances.filter(issued_by=user)
        
    receipts = receipts.order_by('-date', '-created_at')
    issuances = issuances.order_by('-date', '-created_at')

    # Compute cleaning loss warnings
    loss_warnings = {}
    today = datetime.date.today()
    for mat in ['maize', 'wheat']:
        threshold = CleaningLossConfig.get_active_threshold(mat, today)
        if threshold is not None:
            loss_warnings[mat] = threshold

    return render(request, 'procurement/list.html', {
        'current_user': user, 'receipts': receipts, 'issuances': issuances,
        'balance_maize': _get_raw_store_balance('maize'),
        'balance_wheat': _get_raw_store_balance('wheat'),
        'p_rec_m': p_rec_m, 'p_rec_w': p_rec_w,
        'p_iss_m': p_iss_m, 'p_iss_w': p_iss_w,
        'loss_warnings': loss_warnings,
        'f_from': f_from, 'f_to': f_to,
        'today_str': today.isoformat(),
    })


@role_required('md')
def set_receipt_cost(request, receipt_id):
    from decimal import Decimal
    from django.db import transaction
    from accounts.mixins import forbidden_response
    from django.utils import timezone
    from accounts.models import User
    from .forms import PurchaseCostForm

    user = get_current_user(request)
    receipt = get_object_or_404(RawMaterialReceipt, pk=receipt_id)
    form = PurchaseCostForm(request.POST if request.method == 'POST' else None,
                            initial={'cost_per_bag': receipt.cost_per_bag})
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            locked_user = User.objects.select_for_update().filter(pk=user.pk, status='active', role='md').first()
            if not locked_user:
                return forbidden_response(request)
            receipt = get_object_or_404(RawMaterialReceipt.objects.select_for_update(), pk=receipt_id)
            total = form.cleaned_data['cost_per_bag'] * receipt.num_bags
            if receipt.num_bags <= 0 or total > Decimal('999999999999.99'):
                form.add_error('cost_per_bag', 'Invalid total cost.')
            elif receipt.cost_status == 'approved' and not form.cleaned_data['revision_note'].strip():
                form.add_error('revision_note', 'Enter a revision note.')
            else:
                old_data = f'Cost per bag: {receipt.cost_per_bag}; total: {receipt.total_cost}; status: {receipt.cost_status}'
                receipt.cost_per_bag = form.cleaned_data['cost_per_bag']
                receipt.total_cost = total
                receipt.cost_status = 'approved'
                receipt.cost_approved_by = locked_user
                receipt.cost_approved_at = timezone.now()
                receipt.save(update_fields=['cost_per_bag','total_cost','cost_status','cost_approved_by','cost_approved_at'])
                note = form.cleaned_data['revision_note'].strip()
                log_action(request, locked_user, 'procurement', 'SET_COST',
                           f'Purchase cost set for Receipt #{receipt.pk}. Revision note: {note}',
                           'RawMaterialReceipt', receipt.pk, old_data,
                           f'Cost per bag: {receipt.cost_per_bag}; total: {receipt.total_cost}; status: approved')
                messages.success(request, 'Purchase cost saved.')
                return redirect('procurement:list')
    return render(request, 'procurement/set_cost.html', {'current_user': user, 'receipt': receipt, 'form': form})


@role_required('md')
def cleaning_loss_config(request):
    """MD views and adds cleaning loss thresholds per material type."""
    user = get_current_user(request)
    error = None

    if request.method == 'POST':
        try:
            material_type = request.POST.get('material_type')
            max_loss_pct = parse_decimal(request.POST.get('max_loss_pct'), 'Maximum cleaning loss percentage', default=0)
            effective_from = request.POST.get('effective_from')
            notes = request.POST.get('notes', '').strip()

            if not material_type or max_loss_pct <= 0 or not effective_from:
                error = 'All fields are required and max loss % must be positive.'
            else:
                config = CleaningLossConfig.objects.create(
                    material_type=material_type,
                    max_loss_pct=max_loss_pct,
                    effective_from=effective_from,
                    created_by=user,
                    notes=notes,
                )
                log_action(request, user, 'procurement', 'SET_CLEANING_LOSS',
                           f'Set max cleaning loss {max_loss_pct}% for {material_type} from {effective_from}',
                           'CleaningLossConfig', config.pk)
                messages.success(request,
                                 f'Cleaning loss threshold saved: max {max_loss_pct}% for '
                                 f'{material_type.upper()} from {effective_from}.')
                return redirect('procurement:cleaning_loss')
        except Exception as e:
            error = f'Error: {e}'

    configs = CleaningLossConfig.objects.all().order_by('-effective_from')
    today = datetime.date.today()
    active = {
        mat: CleaningLossConfig.get_active_threshold(mat, today)
        for mat in ['maize', 'wheat']
    }

    return render(request, 'procurement/loss_config.html', {
        'current_user': user,
        'configs': configs,
        'active': active,
        'error': error,
        'today': today.isoformat(),
        'material_choices': [('maize', 'Maize'), ('wheat', 'Wheat')],
    })
