from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from accounts.mixins import get_current_user, role_required, store_type_required
from accounts.models import User
from audit.utils import log_action
from finished_store.models import FinishedGoodsReceipt, FinishedGoodsIssuance, Warehouse, WarehouseDelivery, PRODUCT_SIZE_CHOICES
from django.db.models import Sum, Count
import datetime


def _fg_balance(material_type, product_size):
    """Finished packs on hand: the one custody balance
    (FinishedStoreStock, as stock_by_location/custody show it).
    The old accepted-receipts-minus-issuances sum is an old-records
    figure only and must not be shown or gated on as stock."""
    from decimal import Decimal, InvalidOperation
    from bag_stock.models import FinishedStoreStock
    try:
        size = Decimal(str(product_size).replace('kg', ''))
    except InvalidOperation:
        return 0
    return FinishedStoreStock.objects.filter(
        material=material_type, pack_size_kg=size).aggregate(
        t=Sum('packs'))['t'] or 0


def _fg_available(material_type):
    """Finished 10kg packs that can still be sent: on hand minus
    Pending (sent, waiting for the receiver to accept)."""
    from api_v1.balances import pending_finished_packs
    return _fg_balance(material_type, '10kg') - pending_finished_packs(
        material_type)


@role_required('store_officer', 'md')
@store_type_required('finished')
def dashboard(request):
    from procurement.models import MATERIAL_CHOICES
    from sales.models import SalesManagerCollection
    user = get_current_user(request)
    today = datetime.date.today()
    
    f_from = request.GET.get('date_from', '')
    f_to   = request.GET.get('date_to', '')

    from audit.models import AuditLog
    today_activities = AuditLog.objects.filter(user_id=user.pk, timestamp__date=today).order_by('-timestamp')

    balances = {}
    for mat_val, mat_label in MATERIAL_CHOICES:
        for size_val, size_label in PRODUCT_SIZE_CHOICES:
            bal = _fg_balance(mat_val, size_val)
            if bal > 0 or size_val == '10kg':
                balances[f"{mat_val}|{size_val}"] = {
                    'material_label': mat_label.upper(),
                    'size_label': size_label,
                    'qty': bal,
                    'material_val': mat_val
                }

    # Period Activity
    receipts_qs = FinishedGoodsReceipt.objects.filter(status='accepted')
    issuances_qs = FinishedGoodsIssuance.objects.filter(status='accepted')
    if f_from:
        receipts_qs = receipts_qs.filter(date__gte=f_from)
        issuances_qs = issuances_qs.filter(date__gte=f_from)
    if f_to:
        receipts_qs = receipts_qs.filter(date__lte=f_to)
        issuances_qs = issuances_qs.filter(date__lte=f_to)
    
    p_rec = receipts_qs.aggregate(t=Sum('qty_received'))['t'] or 0
    p_iss = issuances_qs.aggregate(t=Sum('qty_issued'))['t'] or 0

    # Dashboard Metrics
    pending_collections = SalesManagerCollection.objects.filter(status='pending').order_by('-date', '-created_at')
    pending_receipts = FinishedGoodsReceipt.objects.filter(status='pending').order_by('-date', '-created_at')
    
    # Real-world handshake: Goods issued to Company channel but not yet GM-acknowledged
    p_issuances = FinishedGoodsIssuance.objects.filter(channel='company', status='pending').order_by('-date', '-created_at')
    if user.role == 'manager':
        pending_company_issuances = p_issuances.filter(approver=user)
    elif user.role == 'md':
        from django.db.models import Q
        pending_company_issuances = p_issuances.filter(Q(approver=user) | Q(approver__isnull=True))
    else:
        pending_company_issuances = p_issuances

    return render(request, 'finished_store/dashboard.html', {
        'current_user': user,
        'balances': balances,
        'p_rec': p_rec, 'p_iss': p_iss,
        'pending_collections': pending_collections,
        'pending_receipts': pending_receipts,
        'pending_company_issuances': pending_company_issuances,
        'today_activities': today_activities,
        'f_from': f_from, 'f_to': f_to,
        'today_str': today.isoformat(),
    })


@role_required('store_officer')
@store_type_required('finished')
def acknowledge_receipt(request, receipt_id):
    """FG Store Officer accepts or rejects a pending FG Receipt submitted by Production."""
    user = get_current_user(request)
    receipt = get_object_or_404(FinishedGoodsReceipt, pk=receipt_id, status='pending')

    if request.method == 'POST':
        action = request.POST.get('action')
        note   = request.POST.get('rejection_note', '').strip()

        if action == 'accept':
            receipt.status      = 'accepted'
            receipt.received_by = user
            receipt.save()
            log_action(request, user, 'finished_store', 'ACCEPT_RECEIPT',
                       f'Accepted FG Receipt #{receipt.pk}: {receipt.qty_received} × {receipt.product_size} | {receipt.packaging_ref}',
                       'FinishedGoodsReceipt', receipt.pk)
            balance_now = _fg_balance(receipt.material_type, receipt.product_size)
            messages.success(request, f'Receipt #{receipt.pk} accepted. {receipt.qty_received} packs added to store. Finished store {receipt.material_type} balance now: {balance_now} packs.')

        elif action == 'reject':
            if not note:
                messages.error(request, 'Please provide a rejection reason.')
                return redirect('finished_store:list')
            receipt.status         = 'rejected'
            receipt.received_by    = user
            receipt.rejection_note = note
            receipt.save()
            log_action(request, user, 'finished_store', 'REJECT_RECEIPT',
                       f'Rejected FG Receipt #{receipt.pk}: {note}',
                       'FinishedGoodsReceipt', receipt.pk)
            messages.warning(request, f'Receipt #{receipt.pk} rejected. Production Officer will be notified.')

    return redirect('finished_store:list')


@role_required('store_officer', md_read='Finished Goods Store Officer')
@store_type_required('finished')
def issue_fg(request):
    """FG issuance for company-channel only. Requires management handshake."""
    user = get_current_user(request)
    error = None

    if request.method == 'POST':
        try:
            date_val = request.POST.get('date')
            material_type = request.POST.get('material_type', 'maize')
            product_size = '10kg'
            qty_issued = int(request.POST.get('qty_issued', 0))
            buyer_name = request.POST.get('buyer_name', '').strip()
            approver_id = request.POST.get('approver_id')
            notes = request.POST.get('notes', '').strip()

            if not date_val or qty_issued <= 0 or not buyer_name or not approver_id:
                error = 'All fields required (Date, Quantity, Buyer Name, Approver).'
            else:
                balance = _fg_available(material_type)
                if qty_issued > balance:
                    error = f'Not enough stock. {material_type.title()} Available: {balance} packs.'
                else:
                    approver = get_object_or_404(User, pk=approver_id)
                    issuance = FinishedGoodsIssuance.objects.create(
                        date=date_val,
                        material_type=material_type,
                        product_size=product_size,
                        qty_issued=qty_issued,
                        channel='company',
                        buyer_name=buyer_name,
                        approver=approver,
                        issued_by=user,
                        notes=notes,
                        status='pending', # New: Always pending until Handshake
                        is_locked=False,  # Unlock so GM can edit if needed
                    )
                    log_action(request, user, 'finished_store', 'INITIATE_ISSUE_FG',
                               f'Sent {qty_issued} packs to company | Pending',
                               'FinishedGoodsIssuance', issuance.pk)
                    messages.info(request, f'Company handover #{issuance.pk} recorded. Pending — waiting for {approver.full_name} to accept. Finished store {material_type} balance is still {balance} packs — stock deducts only when they accept.')
                    return redirect('finished_store:list')
        except Exception as e:
            error = f'Error: {str(e)}'

    from procurement.models import MATERIAL_CHOICES
    
    approvers = User.objects.filter(role__in=['manager', 'md'], status='active')
    
    return render(request, 'finished_store/issue_fg.html', {
        'current_user': user, 'error': error,
        'today': datetime.date.today().isoformat(), 'size_choices': PRODUCT_SIZE_CHOICES,
        'material_choices': MATERIAL_CHOICES, 'approvers': approvers,
        'balance_maize': _fg_balance('maize', '10kg'),
        'balance_wheat': _fg_balance('wheat', '10kg'),
    })


@role_required('store_officer', md_read='Finished Goods Store Officer')
@store_type_required('finished')
def create_sm_collection(request):
    """
    FG Store Officer records goods collected by the Sales Manager.
    Creates a PENDING SalesManagerCollection record.
    The Sales Manager must then acknowledge (accept or reject).

    COMPANY TRUTH: Once accepted, the SM is fully responsible for those goods.
    """
    from sales.models import SalesManagerCollection
    from accounts.models import User
    from pricing.models import PriceConfig
    from procurement.models import MATERIAL_CHOICES

    user = get_current_user(request)
    error = None
    today = datetime.date.today().isoformat()

    sales_managers = User.objects.filter(role='sales_manager', status='active')

    if request.method == 'POST':
        try:
            date_val = datetime.date.fromisoformat(request.POST.get('date'))
            sm_id = request.POST.get('sales_manager_id')
            material_type = request.POST.get('material_type', 'maize')
            qty_sacks = int(request.POST.get('qty_sacks', 0))
            notes = request.POST.get('notes', '').strip()

            if not sm_id or qty_sacks <= 0:
                error = 'Sales Manager and quantity are required.'
            else:
                balance = _fg_available(material_type)
                if qty_sacks > balance:
                    error = (f'Not enough stock. {material_type.title()} Available: '
                             f'{balance} packs. Requested: {qty_sacks}.')
                else:
                    sm = get_object_or_404(User, pk=sm_id, role='sales_manager')

                    # Lookup price from MD config
                    price = PriceConfig.get_active_price('sales_manager', material_type, '10kg', date_val)

                    collection = SalesManagerCollection.objects.create(
                        date=date_val,
                        material_type=material_type,
                        qty_sacks=qty_sacks,
                        store_officer=user,
                        sales_manager=sm,
                        price_per_sack=price or 0,
                        notes=notes,
                        status='pending',
                        is_locked=True,
                    )

                    # Create linked FG Issuance record (also pending — only counts when collection accepted)
                    FinishedGoodsIssuance.objects.create(
                        date=date_val,
                        material_type=material_type,
                        product_size='10kg',
                        qty_issued=qty_sacks,
                        channel='sales_manager',
                        issued_by=user,
                        sm_collection=collection,
                        notes=f'Sales manager collection #{collection.pk} — pending',
                        status='pending',
                        is_locked=True,
                    )

                    log_action(
                        request, user, 'finished_store', 'CREATE_SM_COLLECTION',
                        f'Store recorded {qty_sacks} × {material_type} packs for '
                        f'{sm.full_name} | Pending',
                        'SalesManagerCollection', collection.pk
                    )
                    messages.success(
                        request,
                        f'Collection #{collection.pk} recorded for {sm.full_name}. '
                        f'{qty_sacks} {material_type.title()} packs — pending, waiting for the sales manager to accept.'
                        + (f' Price: ₦{price:,.0f} per pack (Total ₦{float(price) * qty_sacks:,.0f})' if price else
                           ' (No price set — please ask the MD to set the sales manager price.)')
                    )
                    return redirect('finished_store:list')

        except Exception as e:
            error = f'Error: {str(e)}'

    return render(request, 'finished_store/collect_for_sm.html', {
        'current_user': user,
        'error': error,
        'today': today,
        'sales_managers': sales_managers,
        'material_choices': MATERIAL_CHOICES,
        'balances': {
            mat: _fg_balance(mat, '10kg')
            for mat in ['maize', 'wheat']
        },
    })


@role_required('store_officer')
@store_type_required('finished')
def acknowledge_return(request, return_id):
    from finished_store.models import FinishedGoodsReturn
    user = get_current_user(request)
    ret = get_object_or_404(FinishedGoodsReturn, pk=return_id, status='pending')
    
    if request.method == 'POST':
        action = request.POST.get('action')
        note = request.POST.get('rejection_note', '').strip()

        if action == 'accept':
            ret.status = 'accepted'
            ret.received_by = user
            ret.save()
            log_action(request, user, 'finished_store', 'ACCEPT_RETURN', f'Accepted {ret.qty_returned} packs from {ret.returned_by.full_name}', 'FinishedGoodsReturn', ret.pk)
            messages.success(request, f'Return #{ret.pk} accepted. Stock added to Finished Goods store.')
        elif action == 'reject':
            if not note:
                messages.error(request, 'You must provide a reason for rejecting the return.')
                return redirect('finished_store:list')
            ret.status = 'rejected'
            ret.rejection_note = note
            ret.received_by = user
            ret.save()
            log_action(request, user, 'finished_store', 'REJECT_RETURN', f'Rejected {ret.qty_returned} packs. Note: {note}', 'FinishedGoodsReturn', ret.pk)
            messages.warning(request, f'Return #{ret.pk} rejected. Packs go back to Sales.')

    return redirect('finished_store:list')


@role_required('store_officer', 'manager', md_read='Finished Goods Store Officer or General Manager')
@store_type_required('finished')
def acknowledge_issuance(request, issuance_id):
    """
    FG Officer or Manager clicks Issue Goods on a pending sale/company issuance.
    For CHANNEL=COMPANY, only management (manager/md) can accept.
    """
    user = get_current_user(request)
    issuance = get_object_or_404(FinishedGoodsIssuance, pk=issuance_id, status='pending')
    
    if request.method == 'POST':
        action = request.POST.get('action')
        
        if action == 'accept':
            # Check permission for Company Handshake
            if issuance.channel == 'company':
                if issuance.approver and user != issuance.approver:
                    messages.error(request, f'Only the designated approver ({issuance.approver.full_name}) can authorize this Company Handover.')
                    return redirect('finished_store:list')
                elif not issuance.approver and user.role != 'md':
                    messages.error(request, 'Only the Managing Director can authorize Company Handovers.')
                    return redirect('finished_store:list')

            issuance.status = 'accepted'
            # Sync the SalesRecord status based on handed-over goods
            if issuance.sales_record:
                sale = issuance.sales_record
                if sale.is_fully_paid:
                    sale.status = 'paid'
                elif sale.total_paid > 0:
                    sale.status = 'partial'
                else:
                    sale.status = 'issued'
                sale.save(update_fields=['status'])
            elif issuance.channel == 'company' and issuance.product_size == '10kg' and \
                 ("Open" in issuance.notes or "retail" in issuance.notes.lower()):
                # This is an Open Sack auto-request from the OM for piece retail
                from sales.models import CompanyRetailLedger
                CompanyRetailLedger.objects.create(
                    date=issuance.date,
                    material_type=issuance.material_type,
                    action='open_sack',
                    pieces_changed=issuance.qty_issued * 10,
                    recorded_by=user,
                    notes=f"Auto-credit from opening {issuance.qty_issued} packs (handover #{issuance.pk})"
                )
            
            issuance.issued_by = user  # Update to the actual physical issuer
            issuance.save()
            log_action(
                request, user, 'finished_store', 'ACCEPT_ISSUANCE', 
                f'Issued {issuance.qty_issued} {issuance.product_size} (Sale #{issuance.sales_record_id})', 
                'FinishedGoodsIssuance', issuance.pk
            )
            messages.success(request, f'Handover #{issuance.pk} accepted. Goods handed over.')
            
    return redirect('finished_store:list')


@role_required('store_officer', 'md', 'manager')
@store_type_required('finished')
def list_records(request):
    from finished_store.models import FinishedGoodsReturn
    user = get_current_user(request)
    f_from = request.GET.get('date_from', '')
    f_to   = request.GET.get('date_to', '')
    
    receipts = FinishedGoodsReceipt.objects.all()
    issuances = FinishedGoodsIssuance.objects.all()
    historical_returns = FinishedGoodsReturn.objects.all()

    if f_from:
        receipts = receipts.filter(date__gte=f_from)
        issuances = issuances.filter(date__gte=f_from)
        historical_returns = historical_returns.filter(date__gte=f_from)
    if f_to:
        receipts = receipts.filter(date__lte=f_to)
        issuances = issuances.filter(date__lte=f_to)
        historical_returns = historical_returns.filter(date__lte=f_to)
    
    p_rec = receipts.filter(status='accepted').aggregate(t=Sum('qty_received'))['t'] or 0
    p_iss = issuances.filter(status='accepted').aggregate(t=Sum('qty_issued'))['t'] or 0
    p_ret = historical_returns.filter(status='accepted').aggregate(t=Sum('qty_returned'))['t'] or 0

    receipts = receipts.order_by('-date', '-created_at')
    issuances = issuances.order_by('-date', '-created_at')
    historical_returns = historical_returns.order_by('-date', '-created_at')

    from procurement.models import MATERIAL_CHOICES
    balances = {}
    for mat_val, mat_label in MATERIAL_CHOICES:
        for size_val, size_label in PRODUCT_SIZE_CHOICES:
            bal = _fg_balance(mat_val, size_val)
            if bal > 0 or size_val == '10kg':
                balances[f"{mat_val}|{size_val}"] = {
                    'material_label': mat_label.upper(),
                    'size_label': size_label,
                    'qty': bal,
                    'material_val': mat_val
                }

    pending_returns   = FinishedGoodsReturn.objects.filter(status='pending').order_by('-date', '-created_at')
    pending_issuances = FinishedGoodsIssuance.objects.filter(status='pending').order_by('-date', '-created_at')
    pending_receipts  = FinishedGoodsReceipt.objects.filter(status='pending').order_by('-date', '-created_at')
    
    return render(request, 'finished_store/list.html', {
        'current_user': user, 'receipts': receipts, 'issuances': issuances,
        'balances': balances, 'pending_returns': pending_returns,
        'pending_issuances': pending_issuances, 'pending_receipts': pending_receipts,
        'returns': historical_returns,
        'p_rec': p_rec, 'p_iss': p_iss, 'p_ret': p_ret,
        'f_from': f_from, 'f_to': f_to,
        'today_str': datetime.date.today().isoformat(),
    })


# ─────────────────────────────────────────────────────────────────────────────
# WAREHOUSE DELIVERIES (MD/GM request, Nov 2026)
# Finished goods sent to warehouses in other states.
# ─────────────────────────────────────────────────────────────────────────────

@role_required('store_officer', 'manager', 'md')
def warehouses(request):
    """Warehouse picker/Add/Manage UI removed (owner 2026-12-26):
    deliveries type the warehouse name and state. Old links land on
    the deliveries report."""
    return redirect('finished_store:deliveries_report')


@role_required('store_officer', md_read='Finished Goods Store Officer')
@store_type_required('finished')
def record_delivery(request):
    """Finished Goods Officer records a delivery to a warehouse.

    Date is automatic and locked (today). Same canonical rules as
    the app/API: the MD warehouse price for the material must be set
    and is snapshotted on the delivery (later price changes never
    touch it), quantity is capped at Available finished packs
    (on hand minus Pending), and confirming debits
    FinishedStoreStock exactly once. Sending only moves
    Available -> Pending; the total stays until confirmation.
    """
    from sales.views import valid_phone
    from procurement.models import MATERIAL_CHOICES
    user = get_current_user(request)
    error = None
    if request.method == 'POST':
        try:
            # Typed warehouse name/state: no picker, no Warehouse
            # record required or created.
            warehouse_name = request.POST.get('warehouse_name', '').strip()
            state = request.POST.get('state', '').strip()
            driver_name = request.POST.get('driver_name', '').strip()
            driver_phone = request.POST.get('driver_phone', '').strip()
            delivery_name = request.POST.get('delivery_name', '').strip() \
                or warehouse_name or state or 'Warehouse delivery'
            supply_to = request.POST.get('supply_to', '').strip() \
                or request.POST.get('receiver_name', '').strip()
            supply_to_phone = request.POST.get('supply_to_phone', '').strip() \
                or request.POST.get('receiver_phone', '').strip()
            quantity = int(request.POST.get('quantity', 0))
            material_type = request.POST.get('material_type', 'maize')
            notes = request.POST.get('notes', '').strip()
            warehouse = None
            if not warehouse_name:
                error = 'Type the warehouse name.'
            elif not state:
                error = 'Type the state.'
            elif not driver_name:
                error = 'The driver name is required.'
            elif not valid_phone(driver_phone):
                error = 'Enter a valid phone number for the driver (e.g. 08031234567 or +2348031234567).'
            elif not supply_to:
                error = 'The name of the person receiving the goods is required.'
            elif not valid_phone(supply_to_phone):
                error = 'Enter a valid phone number for the receiver (e.g. 08031234567 or +2348031234567).'
            elif quantity <= 0:
                error = 'Quantity must be above zero.'
            elif material_type not in dict(MATERIAL_CHOICES):
                error = 'Choose maize or wheat.'
            else:
                from api_v1.changes_20261230 import warehouse_price
                price = warehouse_price(material_type)
                balance = _fg_balance(material_type, '10kg')
                available = _fg_available(material_type)
                if price is None:
                    error = (f'The MD has not set the warehouse price for '
                             f'{material_type} yet. Ask the MD to set it '
                             f'before goods go to a warehouse.')
                elif quantity > available:
                    error = (f'Not enough stock. {material_type.title()} '
                             f'Available: {available} packs '
                             f'(Total {balance}, the rest is Pending).')
                else:
                    from django.db import transaction
                    with transaction.atomic():
                        issuance = FinishedGoodsIssuance.objects.create(
                            date=datetime.date.today(),
                            material_type=material_type,
                            product_size='10kg',
                            qty_issued=quantity,
                            channel='warehouse',
                            buyer_name=supply_to,
                            issued_by=user,
                            notes=notes,
                            status='pending',
                            is_locked=False,
                        )
                        delivery = WarehouseDelivery.objects.create(
                            warehouse=warehouse,
                            warehouse_name=warehouse_name,
                            state=state,
                            driver_name=driver_name,
                            driver_phone=driver_phone,
                            delivery_name=delivery_name,
                            supply_to=supply_to,
                            supply_to_phone=supply_to_phone,
                            quantity=quantity,
                            material_type=material_type,
                            product_size='10kg',
                            date=datetime.date.today(),
                            recorded_by=user,
                            issuance=issuance,
                            notes=notes,
                            unit_price=price,
                            price_set_at=datetime.datetime.now(
                                datetime.timezone.utc),
                        )
                    log_action(request, user, 'finished_store', 'RECORD_WAREHOUSE_DELIVERY',
                               f'Recorded delivery "{delivery_name}": {quantity} x {material_type} packs to {delivery.display_warehouse_name} for {supply_to}',
                               'WarehouseDelivery', delivery.pk)
                    messages.success(request, f'Delivery "{delivery_name}" recorded at the MD warehouse price ₦{price:,.0f} per pack. Pending — waiting for the receiver to confirm. Finished store {material_type}: Total still {balance} packs, Available now {_fg_available(material_type)} — stock deducts only when the delivery is confirmed.')
                    return redirect('finished_store:deliveries_report')
        except Exception as e:
            error = f'Error saving delivery: {e}'
    return render(request, 'finished_store/delivery_form.html', {
        'current_user': user, 'error': error,
        'today': datetime.date.today().isoformat(),
        'material_choices': MATERIAL_CHOICES,
        'balance_maize': _fg_available('maize'),
        'balance_wheat': _fg_available('wheat'),
    })


@role_required('store_officer', 'manager', 'md')
def deliveries_report(request):
    """Delivery report, filterable by warehouse and date.

    The Finished Goods Store Officer records deliveries; the General
    Manager verifies them; the Managing Director views read-only.
    """
    user = get_current_user(request)
    f_warehouse = request.GET.get('warehouse', '')
    f_from = request.GET.get('date_from', '')
    f_to = request.GET.get('date_to', '')
    deliveries = WarehouseDelivery.objects.select_related('warehouse', 'recorded_by').all()
    if f_warehouse:
        # Filter value is an existing warehouse id, or a typed name.
        if str(f_warehouse).isdigit():
            deliveries = deliveries.filter(warehouse_id=f_warehouse)
        else:
            deliveries = deliveries.filter(
                warehouse_name__iexact=f_warehouse)
    if f_from:
        deliveries = deliveries.filter(date__gte=f_from)
    if f_to:
        deliveries = deliveries.filter(date__lte=f_to)
    deliveries = deliveries.order_by('-date', '-created_at')
    per_warehouse = deliveries.values('warehouse_name').annotate(
        count=Count('id'), qty=Sum('quantity'),
    ).order_by('warehouse_name')
    total_qty = deliveries.aggregate(t=Sum('quantity'))['t'] or 0
    return render(request, 'finished_store/deliveries_report.html', {
        'current_user': user,
        'deliveries': deliveries,
        'per_warehouse': per_warehouse,
        'total_qty': total_qty,
        'f_warehouse': f_warehouse, 'f_from': f_from, 'f_to': f_to,
    })


@role_required('manager', md_read='General Manager')
def confirm_delivery(request, pk):
    """General Manager verifies a warehouse delivery (web = API).

    The Finished Goods Store Officer records the delivery; the
    General Manager phones the receiver and records the confirmation
    or the difference reported — the same actor as the API
    warehouse-deliveries verify/reject endpoints. The Managing
    Director may view read-only. Confirming debits
    FinishedStoreStock through the same canonical accept the API
    uses, exactly once; if the stock is no longer there the whole
    confirmation rolls back and the delivery stays Pending.
    """
    from django.utils import timezone
    user = get_current_user(request)
    delivery = get_object_or_404(WarehouseDelivery, pk=pk, status='pending')
    if request.method == 'POST':
        action = request.POST.get('action')
        confirmer = request.POST.get('confirmed_by_name', '').strip() or delivery.supply_to
        note = request.POST.get('confirm_note', '').strip()
        if action == 'confirm':
            from django.db import transaction
            from api_v1.custody import accept_warehouse_delivery
            try:
                with transaction.atomic():
                    locked = WarehouseDelivery.objects.select_for_update().get(
                        pk=delivery.pk, status='pending')
                    # Canonical debit of FinishedStoreStock; raises
                    # (and rolls back) if the packs are not there.
                    accept_warehouse_delivery(locked)
                    locked.status = 'accepted'
                    locked.received_quantity = locked.quantity
                    locked.confirmed_by_name = confirmer
                    locked.confirmed_at = timezone.now()
                    locked.confirm_note = note
                    locked.save(update_fields=[
                        'status', 'received_quantity', 'confirmed_by_name',
                        'confirmed_at', 'confirm_note'])
                    if locked.issuance:
                        locked.issuance.status = 'accepted'
                        locked.issuance.save(update_fields=['status'])
                    delivery = locked
            except Exception as exc:
                messages.error(request, f'Could not confirm this delivery: {exc} '
                                        'It stays Pending — check the finished store stock.')
                return redirect('finished_store:deliveries_report')
            log_action(request, user, 'finished_store', 'CONFIRM_WAREHOUSE_DELIVERY',
                       f'Receiver {confirmer} confirmed delivery "{delivery.delivery_name}" ({delivery.quantity} x {delivery.material_type})',
                       'WarehouseDelivery', delivery.pk)
            balance_now = _fg_balance(delivery.material_type, delivery.product_size)
            messages.success(request, f'Delivery "{delivery.delivery_name}" confirmed as received. Finished store {delivery.material_type} balance now: {balance_now} packs.')
        elif action == 'difference':
            if not note:
                messages.error(request, 'Describe the difference the receiver reported.')
                return redirect('finished_store:deliveries_report')
            delivery.status = 'rejected'
            delivery.confirmed_by_name = confirmer
            delivery.confirmed_at = timezone.now()
            delivery.confirm_note = note
            delivery.save(update_fields=['status', 'confirmed_by_name', 'confirmed_at', 'confirm_note'])
            if delivery.issuance:
                delivery.issuance.status = 'rejected'
                delivery.issuance.save(update_fields=['status'])
            log_action(request, user, 'finished_store', 'WAREHOUSE_DELIVERY_DIFFERENCE',
                       f'Receiver {confirmer} reported a difference on delivery "{delivery.delivery_name}": {note}',
                       'WarehouseDelivery', delivery.pk)
            messages.warning(request, 'Difference recorded. The delivery is flagged for review.')
        return redirect('finished_store:deliveries_report')
    return render(request, 'finished_store/deliveries_report.html', {
        'current_user': user,
        'deliveries': WarehouseDelivery.objects.filter(status='pending').order_by('-date'),
        'per_warehouse': [],
        'total_qty': 0,
        'f_warehouse': '', 'f_from': '', 'f_to': '',
        'confirm_delivery': delivery,
    })
