from django.shortcuts import render, redirect
from django.http import HttpResponse, HttpResponseRedirect
from django.db.models import Sum, Avg, Count
from accounts.mixins import get_current_user, role_required, store_type_required
from production.models import MillingBatch, PackagingBatch
from clean_store.models import CleanRawIssuance, CleanRawReturn
from cleaning.models import CleanRawReceipt
from finished_store.models import FinishedGoodsReceipt, FinishedGoodsIssuance, FinishedGoodsReturn, PRODUCT_SIZE_CHOICES
from sales.models import SalesRecord
from reconciliation.models import MoneyReceipt, ReconciliationFlag
from accounts.models import User
from audit.models import AuditLog
from procurement.models import RawMaterialReceipt, RawMaterialIssuance
from .utils import get_material_consumption_metrics, get_inventory_valuation
import datetime
from django.db import transaction
from django.contrib import messages
from .models import MonthlySnapshot

@role_required('manager', 'md')
def dashboard_legacy(request):
    user = get_current_user(request)

    # Quick stats (Operational)
    total_batches = MillingBatch.objects.count() + PackagingBatch.objects.count()
    flagged_batches = MillingBatch.objects.filter(flag_level__in=['warning', 'critical']).count()
    open_flags = ReconciliationFlag.objects.filter(resolved=False).count()

    # Calculate global outstanding for Production (bags in hand not yet milled)
    accepted = CleanRawIssuance.objects.filter(status='accepted').aggregate(t=Sum('num_bags'))['t'] or 0
    milled_new = MillingBatch.objects.aggregate(t=Sum('bags_milled_new'))['t'] or 0
    milled_old = MillingBatch.objects.aggregate(t=Sum('outstanding_bags_milled'))['t'] or 0
    returned = CleanRawReturn.objects.filter(status__in=['pending', 'accepted']).aggregate(t=Sum('num_bags'))['t'] or 0
    outstanding_production = max(0, accepted - milled_new - milled_old - returned)

    # ─────────────────────────────────────────────────────────────────
    # OVERARCHING FINANCIAL METRICS (MD ONLY)
    # ─────────────────────────────────────────────────────────────────
    # ─────────────────────────────────────────────────────────────────
    # OVERARCHING FINANCIAL METRICS — split by Material Type (MD ONLY)
    # ─────────────────────────────────────────────────────────────────
    md_metrics = {
        'maize': {
            'produced': 0, 'in_store': 0, 'issued': 0, 'sold': 0,
            'money_received': 0.0, 'outstanding': 0.0, 'inventory_value': 0.0
        },
        'wheat': {
            'produced': 0, 'in_store': 0, 'issued': 0, 'sold': 0,
            'money_received': 0.0, 'outstanding': 0.0, 'inventory_value': 0.0
        }
    }

    from sales.models import SalesRecord, DirectSalePayment, SalesManagerCollection, SalesManagerPayment, SalesResult
    from production.models import BrandSale
    from finished_store.views import _fg_balance
    from finished_store.models import FinishedGoodsIssuance
    from pricing.models import PriceConfig

    if user.role == 'md':
        pass

    from django.utils import timezone
    import datetime

    f_from = request.GET.get('date_from', '')
    f_to   = request.GET.get('date_to', '')

    # Default to current month if NO filters at all
    now = timezone.now()
    if not f_from and not f_to:
        f_from = now.replace(day=1).date().isoformat()
        f_to   = now.date().isoformat()
    
    # Parse dates for query use
    date_from_obj = datetime.date.fromisoformat(f_from) if f_from else None
    date_to_obj   = datetime.date.fromisoformat(f_to) if f_to else None

    for mat in ['maize', 'wheat']:
        # 1. Produced (PackagingBatch) - Filtered
        batch_qs = PackagingBatch.objects.filter(material_type=mat)
        if date_from_obj: batch_qs = batch_qs.filter(date__gte=date_from_obj)
        if date_to_obj:   batch_qs = batch_qs.filter(date__lte=date_to_obj)
        md_metrics[mat]['produced'] = batch_qs.aggregate(t=Sum('qty_10kg'))['t'] or 0

        # 2. In Store - Always All-time (Current Balance)
        md_metrics[mat]['in_store'] = _fg_balance(mat, '10kg')

        # 3. Issued (Accepted FG Issuances) - Filtered
        iss_qs = FinishedGoodsIssuance.objects.filter(material_type=mat, status='accepted')
        if date_from_obj: iss_qs = iss_qs.filter(date__gte=date_from_obj)
        if date_to_obj:   iss_qs = iss_qs.filter(date__lte=date_to_obj)
        md_metrics[mat]['issued'] = iss_qs.aggregate(t=Sum('qty_issued'))['t'] or 0

        # 4. Sold - Filtered
        sm_res_qs = SalesResult.objects.filter(is_corrected=False, material_type=mat)
        if date_from_obj: sm_res_qs = sm_res_qs.filter(date__gte=date_from_obj)
        if date_to_obj:   sm_res_qs = sm_res_qs.filter(date__lte=date_to_obj)
        sm_sold_eq = float(sum(r.equivalent_sacks_sold for r in sm_res_qs))
        
        ds_sold_qs = DirectSalePayment.objects.filter(material_type=mat, status__in=['completed', 'confirmed'])
        if date_from_obj: ds_sold_qs = ds_sold_qs.filter(date__gte=date_from_obj)
        if date_to_obj:   ds_sold_qs = ds_sold_qs.filter(date__lte=date_to_obj)
        ds_sold = ds_sold_qs.aggregate(t=Sum('qty_sold'))['t'] or 0
        md_metrics[mat]['sold'] = sm_sold_eq + float(ds_sold)

        # 5. Money Received & Outstanding
        # Money Received is period-based
        ds_qs_period = DirectSalePayment.objects.filter(material_type=mat, status__in=['completed', 'confirmed'])
        if date_from_obj: ds_qs_period = ds_qs_period.filter(date__gte=date_from_obj)
        if date_to_obj:   ds_qs_period = ds_qs_period.filter(date__lte=date_to_obj)
        for ds in ds_qs_period:
            md_metrics[mat]['money_received'] += float(ds.total_received)

        # Outstanding is always All-time (unpaid debt)
        ds_qs_all = DirectSalePayment.objects.filter(material_type=mat, status__in=['completed', 'confirmed'])
        for ds in ds_qs_all:
            md_metrics[mat]['outstanding'] += float(ds.outstanding)

        # Inventory Value
        sm_price = PriceConfig.get_active_price('sales_team', mat, '10kg', now.date()) or 0
        md_metrics[mat]['inventory_value'] = float(md_metrics[mat]['in_store'] * sm_price)

        # Calculate SM Money dynamically for Maize/Wheat
        for sm in User.objects.filter(role='sales_manager', status='active'):
            # ALL-TIME for ratios & outstanding
            m_coll_all = SalesManagerCollection.objects.filter(sales_manager=sm, material_type='maize', status='accepted').aggregate(t=Sum('total_value'))['t'] or 0
            w_coll_all = SalesManagerCollection.objects.filter(sales_manager=sm, material_type='wheat', status='accepted').aggregate(t=Sum('total_value'))['t'] or 0
            
            m_comm_all = SalesResult.objects.filter(is_corrected=False, recorded_by=sm, material_type='maize').aggregate(t=Sum('commission_amount'))['t'] or 0
            w_comm_all = SalesResult.objects.filter(is_corrected=False, recorded_by=sm, material_type='wheat').aggregate(t=Sum('commission_amount'))['t'] or 0
            
            m_net_owed_all = float(m_coll_all) - float(m_comm_all)
            w_net_owed_all = float(w_coll_all) - float(w_comm_all)
            total_net_all = m_net_owed_all + w_net_owed_all
            
            from sales.models import SalesManagerPayment
            total_paid_all = SalesManagerPayment.objects.filter(sales_manager=sm, status='confirmed').aggregate(t=Sum('amount_cash') + Sum('amount_transfer'))['t'] or 0
            total_paid_all = float(total_paid_all)
            
            if total_net_all > 0:
                m_ratio = m_net_owed_all / total_net_all
                w_ratio = w_net_owed_all / total_net_all
            else:
                m_ratio, w_ratio = 0.5, 0.5
                
            m_paid_all = total_paid_all * m_ratio
            w_paid_all = total_paid_all * w_ratio
            
            md_metrics['maize']['outstanding'] += max(0, m_net_owed_all - m_paid_all)
            md_metrics['wheat']['outstanding'] += max(0, w_net_owed_all - w_paid_all)
            
            # PERIOD-BASED for money_received
            sm_pay_qs = SalesManagerPayment.objects.filter(sales_manager=sm, status='confirmed')
            if date_from_obj: sm_pay_qs = sm_pay_qs.filter(date__gte=date_from_obj)
            if date_to_obj:   sm_pay_qs = sm_pay_qs.filter(date__lte=date_to_obj)
            
            total_paid_period = sm_pay_qs.aggregate(t=Sum('amount_cash') + Sum('amount_transfer'))['t'] or 0
            total_paid_period = float(total_paid_period)
            
            md_metrics['maize']['money_received'] += (total_paid_period * m_ratio)
            md_metrics['wheat']['money_received'] += (total_paid_period * w_ratio)

    staff_roster = User.objects.filter(status='active').exclude(role='md').order_by('role', 'full_name')
    audit_feed = AuditLog.objects.all().order_by('-timestamp')[:15]
    
    today_activities = AuditLog.objects.filter(
        user_id=user.pk,
        timestamp__date=datetime.date.today()
    ).order_by('-timestamp')

    recent_flagged = MillingBatch.objects.filter(flag_level__in=['warning', 'critical']).order_by('-date', '-created_at')[:5]

    # Production outstanding broken down by material
    from clean_store.models import CleanRawIssuance as _CRI, CleanRawReturn as _CRR
    def _prod_outstanding(mat):
        acc = _CRI.objects.filter(material_type=mat, status='accepted').aggregate(t=Sum('num_bags'))['t'] or 0
        mld_new = MillingBatch.objects.filter(material_type=mat).aggregate(t=Sum('bags_milled_new'))['t'] or 0
        mld_old = MillingBatch.objects.filter(material_type=mat).aggregate(t=Sum('outstanding_bags_milled'))['t'] or 0
        ret = _CRR.objects.filter(material_type=mat, status__in=['pending', 'accepted']).aggregate(t=Sum('num_bags'))['t'] or 0
        return max(0, acc - mld_new - mld_old - ret)
    outstanding_production_maize = _prod_outstanding('maize')
    outstanding_production_wheat = _prod_outstanding('wheat')

    # OM Retail and Bran Sales
    from sales.models import CompanyRetailLedger, SalesRecord
    from production.models import BrandSale
    from procurement.models import MATERIAL_CHOICES

    company_sales = SalesRecord.objects.filter(channel='company').order_by('-date', '-created_at')[:10]
    bran_sales = BrandSale.objects.all().order_by('-date', '-created_at')[:10]

    retail_balances = []
    for mat_val, mat_label in MATERIAL_CHOICES:
        pieces = CompanyRetailLedger.objects.filter(material_type=mat_val).aggregate(t=Sum('pieces_changed'))['t'] or 0
        retail_balances.append({'material': mat_label, 'pieces': pieces})

    # SM Accountability Summaries — expose maize/wheat separately
    from sales.views import get_sm_debt, get_sm_goods_holding, get_sm_money_outstanding
    from sales.models import SalesManagerCollection
    sm_list = User.objects.filter(role='sales_manager', status='active').order_by('full_name')
    sm_summaries = []
    for sm in sm_list:
        maize = get_sm_goods_holding(sm, 'maize')
        wheat = get_sm_goods_holding(sm, 'wheat')
        money = get_sm_debt(sm)
        pending_count = SalesManagerCollection.objects.filter(sales_manager=sm, status='pending').count()
        sm_summaries.append({
            'sm': sm,
            'maize_holding': maize,
            'wheat_holding': wheat,
            'goods_balance': maize + wheat,
            'money_outstanding': money,
            'pending_count': pending_count,
        })

    # Real-world handshake: Goods issued to Company channel but not yet GM-acknowledged
    from finished_store.models import FinishedGoodsIssuance
    p_issuances = FinishedGoodsIssuance.objects.filter(channel='company', status='pending').order_by('-date', '-created_at')
    if user.role == 'manager':
        pending_company_issuances = p_issuances.filter(approver=user)
    elif user.role == 'md':
        from django.db.models import Q
        pending_company_issuances = p_issuances.filter(Q(approver=user) | Q(approver__isnull=True))
    else:
        pending_company_issuances = p_issuances

    # Pending SM payments awaiting GM confirmation
    from sales.models import SalesManagerPayment
    pending_sm_payments = SalesManagerPayment.objects.filter(status='pending_gm').order_by('-date', '-created_at')

    # Pending Raw Material Cost Entries (MD Review)
    pending_raw_costs = RawMaterialReceipt.objects.filter(cost_status='pending') if user.role == 'md' else []

    return render(request, 'reports/dashboard.html', {
        'current_user': user,
        'total_batches': total_batches,
        'flagged_batches': flagged_batches,
        'open_flags': open_flags,
        'outstanding_production': outstanding_production,
        'outstanding_production_maize': outstanding_production_maize,
        'outstanding_production_wheat': outstanding_production_wheat,
        'md_metrics': md_metrics,
        'recent_flagged': recent_flagged,
        'staff_roster': staff_roster,
        'audit_feed': audit_feed,
        'company_sales': company_sales,
        'bran_sales': bran_sales,
        'retail_balances': retail_balances,
        'sm_summaries': sm_summaries,
        'pending_company_issuances': pending_company_issuances,
        'pending_sm_payments': pending_sm_payments,
        'pending_raw_costs': pending_raw_costs,
        'today_activities': today_activities,
    })


@role_required('manager', 'md')
def production_report(request):
    user = get_current_user(request)
    f_from = request.GET.get('date_from', '')
    f_to = request.GET.get('date_to', '')
    f_material = request.GET.get('material', '')
    f_flag = request.GET.get('flag', '')

    milling = MillingBatch.objects.all().order_by('-date', '-created_at')
    packaging = PackagingBatch.objects.all().order_by('-date', '-created_at')
    
    if f_from:
        milling = milling.filter(date__gte=f_from)
        packaging = packaging.filter(date__gte=f_from)
    if f_to:
        milling = milling.filter(date__lte=f_to)
        packaging = packaging.filter(date__lte=f_to)
    if f_material:
        milling = milling.filter(material_type=f_material)
        packaging = packaging.filter(material_type=f_material)
    if f_flag:
        milling = milling.filter(flag_level=f_flag)

    milling_totals = milling.aggregate(
        total_raw_kg=Sum('total_raw_kg'),
        total_powder_kg=Sum('bulk_powder_kg'),
        total_loss_kg=Sum('loss_kg'),
    )
    
    packaging_totals = packaging.aggregate(
        total_powder_used=Sum('powder_used_kg'),
        total_output_kg=Sum('total_output_kg'),
        total_loss_kg=Sum('loss_kg'),
    )

    if request.GET.get('export') == 'xlsx':
        return _export_production_xlsx(milling, packaging)

    return render(request, 'reports/production.html', {
        'current_user': user, 'milling': milling, 'packaging': packaging, 
        'milling_totals': milling_totals, 'packaging_totals': packaging_totals,
        'f_from': f_from, 'f_to': f_to, 'f_material': f_material, 'f_flag': f_flag,
    })


def _export_production_xlsx(milling, packaging):
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook()
    
    # Milling Sheet
    ws_m = wb.active
    ws_m.title = 'Milling Report'
    headers_m = ['Batch ID', 'Date', 'Officer', 'Material', 'Shift', 'Bags Collected', 'Bags Milled',
               'Outstanding', 'Powder KG', 'Loss KG', 'Loss %', 'Flag']
    ws_m.append(['NOOR FOODS - Milling Report'])
    ws_m.append(['Generated:', datetime.datetime.now().strftime('%Y-%m-%d %H:%M')])
    ws_m.append([])
    ws_m.append(headers_m)

    for b in milling:
        ws_m.append([
            b.pk, str(b.date), b.production_officer.full_name, b.material_type.upper(),
            b.shift, b.bags_milled_new, b.outstanding_bags_milled,
            float(b.bulk_powder_kg), float(b.loss_kg), float(b.loss_pct), b.flag_level.upper()
        ])
        
    # Packaging Sheet
    ws_p = wb.create_sheet('Packaging Report')
    headers_p = ['Batch ID', 'Date', 'Officer', 'Material', 'Shift', 'Milling Source ID', 'Powder Used KG', 'Sacks Produced (10kg)', 'Output KG', 'Loss KG', 'Loss %']
    ws_p.append(['NOOR FOODS - Packaging Report'])
    ws_p.append(['Generated:', datetime.datetime.now().strftime('%Y-%m-%d %H:%M')])
    ws_p.append([])
    ws_p.append(headers_p)
    
    for p in packaging:
        ws_p.append([
            p.pk, str(p.date), p.production_officer.full_name, p.material_type.upper(),
            p.shift, p.milling_batch_id, float(p.powder_used_kg), p.qty_10kg,
            float(p.total_output_kg), float(p.loss_kg), float(p.loss_pct)
        ])

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename=production_report.xlsx'
    wb.save(response)
    return response


@role_required('manager', 'md')
def store_report(request):
    user = get_current_user(request)
    from procurement.views import _get_raw_store_balance
    from clean_store.views import _get_clean_store_balance
    from api_v1.balances import stock_by_location

    # Current balances only, from the one custody truth
    # (stock_by_location / BagPosition) — never old-record sums.
    dirty_raw = {mat: _get_raw_store_balance(mat)
                 for mat in ('maize', 'wheat')}
    clean_maize = _get_clean_store_balance('maize')
    clean_wheat = _get_clean_store_balance('wheat')
    finished = {(r['key'], r['material']): r
                for r in stock_by_location()}
    fg_rows = []
    for size in [sz for sz, _ in PRODUCT_SIZE_CHOICES]:
        maize = finished.get(('finished_store_packs', 'maize'), {})
        wheat = finished.get(('finished_store_packs', 'wheat'), {})
        maize_total = maize.get('total', 0) if size == '10kg' else 0
        wheat_total = wheat.get('total', 0) if size == '10kg' else 0
        fg_rows.append((size.upper(), maize_total, wheat_total,
                        maize_total + wheat_total))

    return render(request, 'reports/store.html', {
        'current_user': user,
        'dirty_raw': dirty_raw,
        'clean_maize': clean_maize,
        'clean_wheat': clean_wheat,
        'fg_rows': fg_rows,
    })


@role_required('manager', 'md')
def sales_report(request):
    """Sales record report.

    Totals cover the real sales lanes only: team results (corrected
    results excluded), the Sales Manager's own reported sales,
    GM direct sales, and warehouse money recorded on results.
    Legacy SalesRecord rows are shown below as old records and are
    NOT added into any total (they double-count the same goods).
    All totals are database aggregates, never row-by-row sums.
    """
    user = get_current_user(request)
    f_from = request.GET.get('date_from', '')
    f_to = request.GET.get('date_to', '')
    f_person = request.GET.get('sales_person', '')
    f_material = request.GET.get('material', '')

    from decimal import Decimal
    from django.db.models import Q, Sum, Value
    from django.db.models.functions import Coalesce
    from sales.models import (
        SalesPerson, SalesPayment, SalesResult, DirectSalePayment,
        DirectSaleFollowUpPayment,
    )

    sales = SalesRecord.objects.select_related(
        'sales_person', 'recorded_by').prefetch_related(
        'payments').order_by('-date', '-created_at')
    # Corrected team results are replaced records: never counted.
    promoter_sales = SalesResult.objects.filter(
        is_corrected=False).select_related(
        'sales_person', 'recorded_by').order_by('-date', '-created_at')
    from commerce.models import ReportedSale, ReportedCustomerPayment
    from api_v1.models import WarehousePayment
    reported_sales = ReportedSale.objects.select_related(
        'recorded_by').order_by('-date', '-created_at')
    warehouse_results = WarehousePayment.objects.order_by(
        '-date', '-created_at')
    direct_sales_confirmed = DirectSalePayment.objects.filter(
        status__in=['completed', 'confirmed']).select_related(
        'recorded_by').prefetch_related(
        'follow_up_payments').order_by('-date', '-created_at')

    if f_from:
        sales = sales.filter(date__gte=f_from)
        promoter_sales = promoter_sales.filter(date__gte=f_from)
        direct_sales_confirmed = direct_sales_confirmed.filter(date__gte=f_from)
        reported_sales = reported_sales.filter(date__gte=f_from)
        warehouse_results = warehouse_results.filter(date__gte=f_from)
    if f_to:
        sales = sales.filter(date__lte=f_to)
        promoter_sales = promoter_sales.filter(date__lte=f_to)
        direct_sales_confirmed = direct_sales_confirmed.filter(date__lte=f_to)
        reported_sales = reported_sales.filter(date__lte=f_to)
        warehouse_results = warehouse_results.filter(date__lte=f_to)
    if f_person:
        sales = sales.filter(sales_person__name=f_person)
        promoter_sales = promoter_sales.filter(sales_person__name=f_person)
        reported_sales = reported_sales.filter(
            recorded_by__full_name=f_person)
        # Warehouse results belong to a warehouse, not a sales
        # person, so a person filter leaves them out.
        warehouse_results = warehouse_results.none()
    if f_material:
        sales = sales.filter(material_type=f_material)
        promoter_sales = promoter_sales.filter(material_type=f_material)
        direct_sales_confirmed = direct_sales_confirmed.filter(material_type=f_material)
        reported_sales = reported_sales.filter(material=f_material)
        warehouse_results = warehouse_results.filter(material=f_material)

    zero = Value(Decimal('0'))

    # Archive sales (SalesRecord) — field columns only.
    s = sales.aggregate(
        value_sum=Coalesce(Sum('total_value'), zero),
        commission=Coalesce(Sum('commission_amount'), zero),
        net=Coalesce(Sum('net_payable'), zero),
        legacy=Coalesce(Sum('amount_received_cash'), zero)
        + Coalesce(Sum('amount_received_transfer'), zero),
        maize_value=Coalesce(Sum('total_value',
                                  filter=Q(material_type='maize')), zero),
        wheat_value=Coalesce(Sum('total_value',
                                  filter=Q(material_type='wheat')), zero),
        maize_comm=Coalesce(Sum('commission_amount',
                                 filter=Q(material_type='maize')), zero),
        wheat_comm=Coalesce(Sum('commission_amount',
                                 filter=Q(material_type='wheat')), zero),
        maize_legacy=Coalesce(Sum('amount_received_cash',
                                   filter=Q(material_type='maize')), zero)
        + Coalesce(Sum('amount_received_transfer',
                        filter=Q(material_type='maize')), zero),
        wheat_legacy=Coalesce(Sum('amount_received_cash',
                                   filter=Q(material_type='wheat')), zero)
        + Coalesce(Sum('amount_received_transfer',
                        filter=Q(material_type='wheat')), zero),
    )
    # Payments against those sales, split by the parent sale's material.
    # Kept as a separate query so the join cannot multiply the legacy sums.
    pay = SalesPayment.objects.filter(
        sales_record__in=sales.values('pk')).aggregate(
        total=Coalesce(Sum('amount_cash'), zero)
        + Coalesce(Sum('amount_transfer'), zero),
        maize=Coalesce(Sum('amount_cash',
                            filter=Q(sales_record__material_type='maize')),
                       zero)
        + Coalesce(Sum('amount_transfer',
                        filter=Q(sales_record__material_type='maize')),
                   zero),
        wheat=Coalesce(Sum('amount_cash',
                            filter=Q(sales_record__material_type='wheat')),
                       zero)
        + Coalesce(Sum('amount_transfer',
                        filter=Q(sales_record__material_type='wheat')),
                   zero),
    )

    # Team sales (SalesResult) — field columns only.
    p = promoter_sales.aggregate(
        gross=Coalesce(Sum('gross_value'), zero),
        comm=Coalesce(Sum('commission_amount'), zero),
        returned=Coalesce(Sum('amount_returned'), zero),
        maize_gross=Coalesce(Sum('gross_value',
                                  filter=Q(material_type='maize')), zero),
        wheat_gross=Coalesce(Sum('gross_value',
                                  filter=Q(material_type='wheat')), zero),
        maize_returned=Coalesce(Sum('amount_returned',
                                     filter=Q(material_type='maize')), zero),
        wheat_returned=Coalesce(Sum('amount_returned',
                                     filter=Q(material_type='wheat')), zero),
        maize_comm=Coalesce(Sum('commission_amount',
                                 filter=Q(material_type='maize')), zero),
        wheat_comm=Coalesce(Sum('commission_amount',
                                 filter=Q(material_type='wheat')), zero),
    )

    # Factory-gate direct sales — field columns only.
    d = direct_sales_confirmed.aggregate(
        value=Coalesce(Sum('total_sale_value'), zero),
        cash=Coalesce(Sum('amount_received_cash'), zero),
        transfer=Coalesce(Sum('amount_received_transfer'), zero),
        maize_value=Coalesce(Sum('total_sale_value',
                                  filter=Q(material_type='maize')), zero),
        wheat_value=Coalesce(Sum('total_sale_value',
                                  filter=Q(material_type='wheat')), zero),
        maize_cash=Coalesce(Sum('amount_received_cash',
                                 filter=Q(material_type='maize')), zero),
        maize_transfer=Coalesce(Sum('amount_received_transfer',
                                     filter=Q(material_type='maize')), zero),
        wheat_cash=Coalesce(Sum('amount_received_cash',
                                 filter=Q(material_type='wheat')), zero),
        wheat_transfer=Coalesce(Sum('amount_received_transfer',
                                     filter=Q(material_type='wheat')), zero),
    )
    follow = DirectSaleFollowUpPayment.objects.filter(
        sale__in=direct_sales_confirmed.values('pk')).aggregate(
        total=Coalesce(Sum('amount'), zero),
        maize=Coalesce(Sum('amount',
                            filter=Q(sale__material_type='maize')), zero),
        wheat=Coalesce(Sum('amount',
                            filter=Q(sale__material_type='wheat')), zero),
    )

    # Sales Manager's own reported sales: value, retained
    # commission, and customer money actually received.
    r = reported_sales.aggregate(
        value=Coalesce(Sum('total'), zero),
        comm=Coalesce(Sum('commission_amount'), zero),
        maize_value=Coalesce(Sum('total',
                                 filter=Q(material='maize')), zero),
        wheat_value=Coalesce(Sum('total',
                                 filter=Q(material='wheat')), zero),
        maize_comm=Coalesce(Sum('commission_amount',
                                filter=Q(material='maize')), zero),
        wheat_comm=Coalesce(Sum('commission_amount',
                                filter=Q(material='wheat')), zero),
    )
    rpay = ReportedCustomerPayment.objects.filter(
        sale__in=reported_sales.values('pk')).aggregate(
        total=Coalesce(Sum('amount'), zero),
        maize=Coalesce(Sum('amount',
                           filter=Q(sale__material='maize')), zero),
        wheat=Coalesce(Sum('amount',
                           filter=Q(sale__material='wheat')), zero),
    )
    # Warehouse sales count when the result is recorded, at the
    # money actually recorded (no commission). The rest of the
    # packs stay at the warehouse, so value == received here and
    # nothing is invented as outstanding.
    w = warehouse_results.aggregate(
        total_amount=Coalesce(Sum('amount'), zero),
        maize=Coalesce(Sum('amount',
                           filter=Q(material='maize')), zero),
        wheat=Coalesce(Sum('amount',
                           filter=Q(material='wheat')), zero),
    )

    # Compose the totals from the real lanes only. Legacy
    # SalesRecord aggregates (s / pay above) are kept for the
    # labelled old-records section and deliberately excluded.
    tv = (float(p['gross']) + float(d['value'])
          + float(r['value']) + float(w['total_amount']))
    tc = float(p['comm']) + float(r['comm'])
    tn = tv - tc
    tr = (float(p['returned'])
          + float(d['cash']) + float(d['transfer'])
          + float(follow['total'])
          + float(rpay['total']) + float(w['total_amount']))
    tout = max(0, tn - tr)

    maize_value = (float(p['maize_gross']) + float(d['maize_value'])
                   + float(r['maize_value']) + float(w['maize']))
    wheat_value = (float(p['wheat_gross']) + float(d['wheat_value'])
                   + float(r['wheat_value']) + float(w['wheat']))
    maize_received = (float(p['maize_returned'])
                      + float(d['maize_cash']) + float(d['maize_transfer'])
                      + float(follow['maize'])
                      + float(rpay['maize']) + float(w['maize']))
    wheat_received = (float(p['wheat_returned'])
                      + float(d['wheat_cash']) + float(d['wheat_transfer'])
                      + float(follow['wheat'])
                      + float(rpay['wheat']) + float(w['wheat']))
    maize_comm = float(p['maize_comm']) + float(r['maize_comm'])
    wheat_comm = float(p['wheat_comm']) + float(r['wheat_comm'])
    # Period outstanding on these sales (net due - received in the
    # period). The current owed balance is shown separately below
    # from the same aggregate the app uses (SM / Warehouse / GM).
    from operations.website_balances import owed_breakdown
    owed = owed_breakdown()
    maize_outstanding = max(0, (maize_value - maize_comm) - maize_received)
    wheat_outstanding = max(0, (wheat_value - wheat_comm) - wheat_received)

    all_persons = SalesPerson.objects.all().order_by('name')

    return render(request, 'reports/sales.html', {
        'current_user': user,
        'sales': sales,
        'legacy_total_value': float(s['value_sum']),
        'promoter_sales': promoter_sales,
        'reported_sales': reported_sales,
        'warehouse_results': warehouse_results,
        'direct_sales': direct_sales_confirmed,
        'total_value': tv,
        'total_commission': tc,
        'total_net': tn,
        'total_received': tr,
        'total_outstanding': tout,
        'maize_value': maize_value,
        'wheat_value': wheat_value,
        'maize_received': maize_received,
        'wheat_received': wheat_received,
        'maize_outstanding': maize_outstanding,
        'wheat_outstanding': wheat_outstanding,
        'owed': owed,
        'all_persons': all_persons,
        'f_from': f_from, 'f_to': f_to, 'f_person': f_person, 'f_material': f_material,
    })


@role_required('manager', 'md', 'store_officer')
@store_type_required('raw')
def bran_sales_report(request):
    """Full historical view of bran sales with filtering and totals.
    Also shows the bran balance: bran received from milling minus bran
    sold. The raw store officer records both, so he sees this too."""
    user = get_current_user(request)
    f_from = request.GET.get('date_from', '')
    f_to = request.GET.get('date_to', '')
    f_material = request.GET.get('material', '')

    from production.models import BrandSale, BranReceipt
    from sales.views import get_bran_balance
    bran_sales = BrandSale.objects.all().order_by('-date', '-created_at')
    bran_receipts = BranReceipt.objects.all().order_by('-date', '-created_at')

    if f_from:
        bran_sales = bran_sales.filter(date__gte=f_from)
        bran_receipts = bran_receipts.filter(date__gte=f_from)
    if f_to:
        bran_sales = bran_sales.filter(date__lte=f_to)
        bran_receipts = bran_receipts.filter(date__lte=f_to)
    if f_material:
        bran_sales = bran_sales.filter(material_type=f_material)
        bran_receipts = bran_receipts.filter(material_type=f_material)

    # Calculate totals
    summary = bran_sales.aggregate(
        total_sacks=Sum('qty_sacks'),
        total_value=Sum('total_amount'),
        total_cash=Sum('amount_cash'),
        total_transfer=Sum('amount_transfer')
    )
    received_total = bran_receipts.aggregate(t=Sum('qty_sacks'))['t'] or 0

    return render(request, 'reports/bran_sales.html', {
        'current_user': user,
        'bran_sales': bran_sales,
        'bran_receipts': bran_receipts,
        'summary': summary,
        'received_total': received_total,
        'balance_maize': get_bran_balance('maize'),
        'balance_wheat': get_bran_balance('wheat'),
        'f_from': f_from, 'f_to': f_to, 'f_material': f_material,
    })


@role_required('manager', 'md')
def outstanding_report(request):
    user = get_current_user(request)

    # Production Balances: raw bags issued to a production officer but not yet milled
    from accounts.models import User
    from sales.views import get_sm_debt, get_sm_goods_holding, get_sm_money_outstanding
    from sales.models import SalesManagerCollection
    prod_users = User.objects.filter(role='production_officer', status='active')
    prod_balances = []
    for u in prod_users:
        # Per-material balance for production officer
        def _po_bal(mat):
            return _production_officer_clean_balance(u, mat)
        maize_bal = _po_bal('maize')
        wheat_bal = _po_bal('wheat')
        total_bal = maize_bal + wheat_bal
        if total_bal > 0:
            prod_balances.append({'user': u, 'balance': total_bal, 'maize_balance': maize_bal, 'wheat_balance': wheat_bal})

    # Sales Balances: money outstanding per Sales Manager — with per-material goods split
    sales_managers = User.objects.filter(role='sales_manager', status='active').order_by('full_name')
    sales_balances = []
    for sm in sales_managers:
        maize_holding = get_sm_goods_holding(sm, 'maize')
        wheat_holding = get_sm_goods_holding(sm, 'wheat')
        goods_holding = maize_holding + wheat_holding
        money_out = get_sm_debt(sm)
        record_count = SalesManagerCollection.objects.filter(sales_manager=sm).count()

        if goods_holding > 0 or money_out > 0:
            sales_balances.append({
                'sm': sm,
                'maize_holding': maize_holding,
                'wheat_holding': wheat_holding,
                'goods_holding': goods_holding,
                'outstanding': money_out,
                'record_count': record_count,
            })

    recon_flags = ReconciliationFlag.objects.filter(resolved=False).order_by('-date', '-created_at')
    from operations.website_balances import owed_breakdown
    return render(request, 'reports/outstanding.html', {
        'current_user': user,
        'prod_outstanding': prod_balances,
        'sales_balances': sales_balances,
        'recon_flags': recon_flags,
        'owed': owed_breakdown(),
    })


@role_required('manager', 'md')
def company_flow(request):
    """Full goods-to-money pipeline. Money totals only visible to MD."""
    user = get_current_user(request)
    show_money = (user.role == 'md')

    from clean_store.views import _get_clean_store_balance
    from finished_store.views import _fg_balance
    from procurement.models import RawMaterialReceipt, RawMaterialIssuance
    from accounts.models import User
    from sales.views import get_sm_debt, get_sm_goods_holding, get_sm_money_outstanding, get_gm_goods_holding, get_company_goods_holding
    from sales.models import (
        SalesManagerCollection, SalesManagerPayment, SalesRecord,
        CompanyRetailLedger, SalesResult, DirectSalePayment
    )
    from production.models import BrandSale

    # 2. Standardized Intelligence Window
    from django.utils import timezone
    from datetime import timedelta
    range_type = request.GET.get('range', 'month')
    now = timezone.now()
    
    start_date = None
    end_date = now.date()

    if range_type == 'week':
        start_date = (now - timedelta(days=now.weekday())).date()
    elif range_type == 'year':
        start_date = now.replace(month=1, day=1).date()
    elif range_type == 'all':
        start_date = None
        end_date = None
    else: # Default: month
        start_date = now.replace(day=1).date()

    # Manual Overrides
    f_from = request.GET.get('date_from', '')
    f_to = request.GET.get('date_to', '')
    if f_from: 
        try: start_date = datetime.date.fromisoformat(f_from)
        except: pass
    if f_to: 
        try: end_date = datetime.date.fromisoformat(f_to)
        except: pass

    # --- Query Helpers ---
    def _filter_date(qs, date_field='date'):
        if start_date:
            lookup = f"{date_field}__gte"
            qs = qs.filter(**{lookup: start_date})
        if end_date:
            lookup = f"{date_field}__lte"
            qs = qs.filter(**{lookup: end_date})
        return qs

    # Stage 1: Raw Store
    raw_maize_in  = _filter_date(RawMaterialReceipt.objects.filter(material_type='maize')).aggregate(t=Sum('num_bags'))['t'] or 0
    raw_wheat_in  = _filter_date(RawMaterialReceipt.objects.filter(material_type='wheat')).aggregate(t=Sum('num_bags'))['t'] or 0
    raw_maize_out = _filter_date(RawMaterialIssuance.objects.filter(material_type='maize')).aggregate(t=Sum('num_bags_issued'))['t'] or 0
    raw_wheat_out = _filter_date(RawMaterialIssuance.objects.filter(material_type='wheat')).aggregate(t=Sum('num_bags_issued'))['t'] or 0
    
    # Balance is the current custody balance (BagPosition raw_store);
    # the in/out figures above are old-record period activity.
    from procurement.views import _get_raw_store_balance
    def _raw_bal(mat):
        return _get_raw_store_balance(mat)
    raw_maize_bal = _raw_bal('maize')
    raw_wheat_bal = _raw_bal('wheat')

    # Stage 2: Clean Store
    clean_maize_in  = _filter_date(CleanRawReceipt.objects.filter(material_type='maize')).aggregate(t=Sum('num_bags'))['t'] or 0
    clean_wheat_in  = _filter_date(CleanRawReceipt.objects.filter(material_type='wheat')).aggregate(t=Sum('num_bags'))['t'] or 0
    clean_maize_bal = _get_clean_store_balance('maize')
    clean_wheat_bal = _get_clean_store_balance('wheat')
    clean_maize_out = _filter_date(CleanRawIssuance.objects.filter(material_type='maize')).aggregate(t=Sum('num_bags'))['t'] or 0
    clean_wheat_out = _filter_date(CleanRawIssuance.objects.filter(material_type='wheat')).aggregate(t=Sum('num_bags'))['t'] or 0

    # Stage 3: Production — split by material
    def _milled(mat):
        qs = MillingBatch.objects.filter(material_type=mat)
        qs = _filter_date(qs)
        n = qs.aggregate(t=Sum('bags_milled_new'))['t'] or 0
        o = qs.aggregate(t=Sum('outstanding_bags_milled'))['t'] or 0
        return n + o
    
    maize_bags_milled = _milled('maize')
    wheat_bags_milled = _milled('wheat')
    
    maize_powder_produced = float(_filter_date(MillingBatch.objects.filter(material_type='maize')).aggregate(t=Sum('bulk_powder_kg'))['t'] or 0)
    wheat_powder_produced = float(_filter_date(MillingBatch.objects.filter(material_type='wheat')).aggregate(t=Sum('bulk_powder_kg'))['t'] or 0)
    
    maize_powder_used = float(_filter_date(PackagingBatch.objects.filter(material_type='maize')).aggregate(t=Sum('powder_used_kg'))['t'] or 0)
    wheat_powder_used = float(_filter_date(PackagingBatch.objects.filter(material_type='wheat')).aggregate(t=Sum('powder_used_kg'))['t'] or 0)
    
    maize_sacks_produced  = _filter_date(PackagingBatch.objects.filter(material_type='maize')).aggregate(t=Sum('qty_10kg'))['t'] or 0
    wheat_sacks_produced  = _filter_date(PackagingBatch.objects.filter(material_type='wheat')).aggregate(t=Sum('qty_10kg'))['t'] or 0
    
    # Flour balance is the current custody holding (PowderHolding).
    def _powder_bal(mat):
        from bag_stock.models import PowderHolding
        return float(PowderHolding.objects.filter(
            material=mat).aggregate(t=Sum('kg'))['t'] or 0)
    maize_powder_bal = _powder_bal('maize')
    wheat_powder_bal = _powder_bal('wheat')

    prod_users = User.objects.filter(role='production_officer', status='active')
    prod_officer_rows = []
    for u in prod_users:
        acc_qs = CleanRawIssuance.objects.filter(issued_to=u, status='accepted')
        acc = _filter_date(acc_qs).aggregate(t=Sum('num_bags'))['t'] or 0
        
        mld_qs = MillingBatch.objects.filter(production_officer=u)
        mld = _filter_date(mld_qs).aggregate(a=Sum('bags_milled_new'), b=Sum('outstanding_bags_milled'))
        mld_total = (mld['a'] or 0) + (mld['b'] or 0)
        
        ret_qs = CleanRawReturn.objects.filter(returned_by=u, status__in=['pending', 'accepted'])
        ret = _filter_date(ret_qs).aggregate(t=Sum('num_bags'))['t'] or 0
        
        # Officer balance is the current custody holding
        # (ProductionHolding clean bags in hand, both materials).
        from bag_stock.models import ProductionHolding
        bal = ProductionHolding.objects.filter(officer=u).aggregate(
            t=Sum('bags'))['t'] or 0
        
        prod_officer_rows.append({'user': u, 'accepted': acc, 'milled': mld_total, 'returned': ret, 'balance': bal})

    # Stage 4: Finished Goods Store — split by material
    fg_maize_in  = _filter_date(FinishedGoodsReceipt.objects.filter(material_type='maize', status='accepted')).aggregate(t=Sum('qty_received'))['t'] or 0
    fg_wheat_in  = _filter_date(FinishedGoodsReceipt.objects.filter(material_type='wheat', status='accepted')).aggregate(t=Sum('qty_received'))['t'] or 0
    fg_maize_out = _filter_date(FinishedGoodsIssuance.objects.filter(material_type='maize', status='accepted')).aggregate(t=Sum('qty_issued'))['t'] or 0
    fg_wheat_out = _filter_date(FinishedGoodsIssuance.objects.filter(material_type='wheat', status='accepted')).aggregate(t=Sum('qty_issued'))['t'] or 0
    fg_maize_bal = _fg_balance('maize', '10kg')
    fg_wheat_bal = _fg_balance('wheat', '10kg')
    fg_in  = fg_maize_in + fg_wheat_in
    fg_out = fg_maize_out + fg_wheat_out
    fg_bal = fg_maize_bal + fg_wheat_bal

    # Stage 5: Bran Sales & Byproducts
    brand_sales = _filter_date(BrandSale.objects.all())
    total_brand_sacks = brand_sales.aggregate(t=Sum('qty_sacks'))['t'] or 0
    brand_sales_value = float(brand_sales.aggregate(t=Sum('total_amount'))['t'] or 0)
    brand_received    = float(brand_sales.aggregate(t=Sum('amount_cash'))['t'] or 0) + float(brand_sales.aggregate(t=Sum('amount_transfer'))['t'] or 0)
    brand_outstanding = max(0, brand_sales_value - brand_received)

    # Stage 6: Sales -> Money (Sales Manager Level) — with per-material split
    sales_managers = User.objects.filter(role='sales_manager', status='active').order_by('full_name')
    sm_rows = []
    total_sacks_collected   = 0
    total_goods_outstanding = 0
    total_money_outstanding = 0
    total_money_received    = 0
    total_sales_value       = 0

    for sm in sales_managers:
        # Goods collected per material (accepted)
        maize_coll = _filter_date(SalesManagerCollection.objects.filter(sales_manager=sm, status='accepted', material_type='maize'))
        wheat_coll = _filter_date(SalesManagerCollection.objects.filter(sales_manager=sm, status='accepted', material_type='wheat'))
        maize_collected = sum(c.qty_sacks for c in maize_coll)
        wheat_collected = sum(c.qty_sacks for c in wheat_coll)
        collected = maize_collected + wheat_collected
        
        coll_val = sum(c.total_value for c in maize_coll) + sum(c.total_value for c in wheat_coll)
        
        # Real Sold (Promoter level)
        res_qs = _filter_date(SalesResult.objects.filter(is_corrected=False, recorded_by=sm))
        sold_eq = float(sum(r.equivalent_sacks_sold for r in res_qs))
        res_val = res_qs.aggregate(t=Sum('gross_value'))['t'] or 0

        # Money received (confirmed)
        payments = _filter_date(SalesManagerPayment.objects.filter(sales_manager=sm, status='confirmed'))
        received = sum(p.total for p in payments)

        maize_bal = get_sm_goods_holding(sm, 'maize')
        wheat_bal = get_sm_goods_holding(sm, 'wheat')
        goods_bal = maize_bal + wheat_bal
        money_out = get_sm_debt(sm)

        total_sacks_collected   += collected
        total_goods_outstanding += goods_bal
        total_money_outstanding += money_out
        total_money_received    += received
        total_sales_value       += float(res_val) # Real revenue from results

        sm_rows.append({
            'sm': sm,
            'maize_collected': maize_collected,
            'wheat_collected': wheat_collected,
            'collected': collected,
            'sold_eq': sold_eq,
            'maize_balance': maize_bal,
            'wheat_balance': wheat_bal,
            'goods_balance': goods_bal,
            'money_outstanding': money_out,
            'money_received': received,
            'total_sales_value': float(res_val),
            'coll_value': coll_val,
        })

    # GM & MD Direct Sales Context (separate pools)
    gm_maize_hand = get_gm_goods_holding('maize')
    gm_wheat_hand = get_gm_goods_holding('wheat')
    
    # Per-user breakdown
    gm_users = User.objects.filter(role='manager', status='active')
    md_users = User.objects.filter(role='md', status='active')
    gm_user_maize = sum(get_company_goods_holding(u, 'maize') for u in gm_users)
    gm_user_wheat = sum(get_company_goods_holding(u, 'wheat') for u in gm_users)
    md_user_maize = sum(get_company_goods_holding(u, 'maize') for u in md_users)
    md_user_wheat = sum(get_company_goods_holding(u, 'wheat') for u in md_users)
    
    gm_maize_pieces = CompanyRetailLedger.objects.filter(material_type='maize').aggregate(t=Sum('pieces_changed'))['t'] or 0
    gm_wheat_pieces = CompanyRetailLedger.objects.filter(material_type='wheat').aggregate(t=Sum('pieces_changed'))['t'] or 0
    
    gm_ds_qs = _filter_date(DirectSalePayment.objects.filter(status__in=['completed', 'confirmed']))
    gm_revenue = float(gm_ds_qs.aggregate(t=Sum('total_sale_value'))['t'] or 0)
    gm_received = float(gm_ds_qs.aggregate(t=Sum('amount_received_cash') + Sum('amount_received_transfer'))['t'] or 0)

    company_total_revenue = float(total_sales_value) + float(brand_sales_value) + gm_revenue
    company_received_money = float(total_money_received) + float(brand_received) + gm_received
    # Money outstanding is the one owed-to-company total (SM sold
    # + unsold, warehouses unpaid, GM not yet sent to MD), never
    # a period sum with bran/customer unpaid mixed in.
    from operations.website_balances import owed_breakdown
    company_outstanding_money = float(owed_breakdown()['total'])

    # Inventory Valuation (New)
    from .utils import get_inventory_valuation
    inv_maize = get_inventory_valuation('maize')
    inv_wheat = get_inventory_valuation('wheat')
    total_inventory_value = inv_maize['total_value'] + inv_wheat['total_value']

    return render(request, 'reports/company_flow.html', {
        'current_user': user, 'show_money': show_money,
        'raw_maize_in': raw_maize_in, 'raw_wheat_in': raw_wheat_in,
        'raw_maize_out': raw_maize_out, 'raw_wheat_out': raw_wheat_out,
        'raw_maize_bal': raw_maize_bal, 'raw_wheat_bal': raw_wheat_bal,
        'clean_maize_in': clean_maize_in, 'clean_wheat_in': clean_wheat_in,
        'clean_maize_out': clean_maize_out, 'clean_wheat_out': clean_wheat_out,
        'clean_maize_bal': clean_maize_bal, 'clean_wheat_bal': clean_wheat_bal,
        'maize_bags_milled': maize_bags_milled, 'wheat_bags_milled': wheat_bags_milled,
        'maize_powder_produced': maize_powder_produced, 'wheat_powder_produced': wheat_powder_produced,
        'maize_powder_used': maize_powder_used, 'wheat_powder_used': wheat_powder_used,
        'maize_powder_bal': maize_powder_bal, 'wheat_powder_bal': wheat_powder_bal,
        'maize_sacks_produced': maize_sacks_produced, 'wheat_sacks_produced': wheat_sacks_produced,
        'total_sacks_produced': maize_sacks_produced + wheat_sacks_produced,
        'prod_officer_rows': prod_officer_rows,
        'fg_in': fg_in, 'fg_out': fg_out, 'fg_bal': fg_bal,
        'fg_maize_in': fg_maize_in, 'fg_wheat_in': fg_wheat_in,
        'fg_maize_out': fg_maize_out, 'fg_wheat_out': fg_wheat_out,
        'fg_maize_bal': fg_maize_bal, 'fg_wheat_bal': fg_wheat_bal,
        'total_brand_sacks': total_brand_sacks, 'brand_sales_value': brand_sales_value,
        'brand_received': brand_received, 'brand_outstanding': brand_outstanding,
        'sm_rows': sm_rows,
        'total_sacks_collected': total_sacks_collected,
        'total_goods_outstanding': total_goods_outstanding,
        'total_money_outstanding': total_money_outstanding,
        'total_money_received': total_money_received,
        'total_sales_value': total_sales_value,
        'gm_maize_hand': gm_maize_hand, 'gm_wheat_hand': gm_wheat_hand,
        'gm_user_maize': gm_user_maize, 'gm_user_wheat': gm_user_wheat,
        'md_user_maize': md_user_maize, 'md_user_wheat': md_user_wheat,
        'gm_maize_pieces': gm_maize_pieces, 'gm_wheat_pieces': gm_wheat_pieces,
        'gm_revenue': gm_revenue,
        'company_total_revenue': company_total_revenue,
        'company_received_money': company_received_money,
        'company_outstanding_money': company_outstanding_money,
        'total_inventory_value': total_inventory_value,
        'inv_maize': inv_maize,
        'inv_wheat': inv_wheat,
        'active_range': range_type,
    })


@role_required('md')
def md_insights(request):
    """
    MD Dashboard: high level insights, charts, period analysis. Phase 8.
    """
    user = get_current_user(request)

    from procurement.models import RawMaterialReceipt, RawMaterialIssuance
    from clean_store.views import _get_clean_store_balance
    from finished_store.views import _fg_balance
    from .utils import get_inventory_valuation
    from sales.models import SalesManagerCollection, SalesManagerPayment, SalesPerson, SalesDistributionRecord, SalesResult
    from accounts.models import User
    from production.models import BrandSale
    import json
    from django.db.models.functions import TruncMonth
    from django.utils import timezone

    range_type = request.GET.get('range', 'month')
    f_from = request.GET.get('date_from', '')
    f_to   = request.GET.get('date_to', '')

    now = timezone.now()
    if not f_from and not f_to:
        if range_type == 'month':
            f_from = now.replace(day=1).date().isoformat()
            f_to   = now.date().isoformat()
        # You could add other range logic here if needed, 
        # but defaulting to ISO month is safe for now.

    date_from_obj = datetime.date.fromisoformat(f_from) if f_from else None
    date_to_obj   = datetime.date.fromisoformat(f_to) if f_to else None

    # 1. Total Store Summary Layer (No money shown here)
    from procurement.views import _get_raw_store_balance
    dirty_maize = _get_raw_store_balance('maize')
    clean_maize = _get_clean_store_balance('maize')
    fg_maize    = _fg_balance('maize', '10kg')

    dirty_wheat = _get_raw_store_balance('wheat')
    clean_wheat = _get_clean_store_balance('wheat')
    fg_wheat    = _fg_balance('wheat', '10kg')

    # 1b. Inventory Valuation (New)
    inv_maize = get_inventory_valuation('maize')
    inv_wheat = get_inventory_valuation('wheat')
    total_inventory_value = inv_maize['total_value'] + inv_wheat['total_value']
    sales_managers = User.objects.filter(role='sales_manager', status='active')
    sm_holdings = []
    for sm in sales_managers:
        from sales.views import get_sm_debt, get_sm_goods_holding, get_sm_money_outstanding
        goods = get_sm_goods_holding(sm)
        money = get_sm_debt(sm)
        if goods > 0 or money > 0:
            sm_holdings.append({
                'name': sm.full_name,
                'goods': goods,
                'money': money
            })

    # 3. Best/Worst Sales Persons (Performance)
    all_sps = SalesPerson.objects.filter(status='active')
    sp_ranks = []
    for sp in all_sps:
        issued_qs = SalesDistributionRecord.objects.filter(sales_person=sp)
        res_qs = SalesResult.objects.filter(is_corrected=False, sales_person=sp)
        
        if date_from_obj:
            issued_qs = issued_qs.filter(date__gte=date_from_obj)
            res_qs = res_qs.filter(date__gte=date_from_obj)
        if date_to_obj:
            issued_qs = issued_qs.filter(date__lte=date_to_obj)
            res_qs = res_qs.filter(date__lte=date_to_obj)

        issued = issued_qs.aggregate(t=Sum('qty_given'))['t'] or 0
        sold = float(sum(r.equivalent_sacks_sold for r in res_qs))
        pct = (sold / float(issued) * 100) if issued > 0 else 0
        if issued > 0:
            sp_ranks.append({
                'name': sp.name,
                'channel': sp.get_channel_display(),
                'issued': issued,
                'sold': sold,
                'pct': round(pct, 1)
            })
    sp_ranks.sort(key=lambda x: x['sold'], reverse=True)
    top_sps = sp_ranks[:5]

    # 4. Chart Data: Monthly Sales vs Collections
    # Group accepted collections by month
    monthly_colls = SalesManagerCollection.objects.filter(status='accepted').annotate(
        month=TruncMonth('date')
    ).values('month').annotate(total=Sum('qty_sacks')).order_by('month')

    monthly_sales = SalesResult.objects.all()
    # Manual monthly aggregation for property-based Sum
    # (Since property-based Sum isn't possible in ORM aggregate)
    sales_by_month = {}
    for r in monthly_sales:
        r_date = r.date
        if isinstance(r_date, str):
            try:
                r_date = datetime.date.fromisoformat(r_date[:10])
            except ValueError:
                continue
        if not hasattr(r_date, 'replace'):
            continue
            
        m_key = r_date.replace(day=1)
        sales_by_month[m_key] = sales_by_month.get(m_key, 0) + r.equivalent_sacks_sold

    months_list = []
    colls_list = []
    sales_list = []

    # Simple merging for charts (assuming current year focus)
    this_year = datetime.date.today().year
    month_names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    
    # Initialize 12 months with 0
    chart_data = {m: {'colls': 0, 'sales': 0} for m in month_names}

    for c in monthly_colls:
        if c['month'] and c['month'].year == this_year:
            m_name = c['month'].strftime('%b')
            if m_name in chart_data:
                chart_data[m_name]['colls'] = c['total']
                
    for m_key, val in sales_by_month.items():
        if m_key.year == this_year:
            m_name = m_key.strftime('%b')
            if m_name in chart_data:
                chart_data[m_name]['sales'] = float(val)

    for m in month_names:
        months_list.append(m)
        colls_list.append(chart_data[m]['colls'])
        sales_list.append(chart_data[m]['sales'])

    # 4b. Chart Data: Weekly Sales vs Collections (Current Month)
    today = datetime.date.today()
    this_month = today.month
    
    current_month_colls = SalesManagerCollection.objects.filter(status='accepted', date__year=this_year, date__month=this_month)
    current_month_sales = SalesResult.objects.filter(is_corrected=False, date__year=this_year, date__month=this_month)
    
    weeks_list = ['Week 1', 'Week 2', 'Week 3', 'Week 4', 'Week 5']
    weekly_chart_data = {w: {'colls': 0, 'sales': 0} for w in weeks_list}
    
    for c in current_month_colls:
        c_date = c.date
        if isinstance(c_date, str):
            try:
                c_date = datetime.date.fromisoformat(c_date[:10])
            except ValueError:
                continue
        if c_date and hasattr(c_date, 'day'):
            w_idx = (c_date.day - 1) // 7
            w_name = f'Week {w_idx + 1}'
            if w_name in weekly_chart_data:
                weekly_chart_data[w_name]['colls'] += c.qty_sacks
            
    for s in current_month_sales:
        s_date = s.date
        if isinstance(s_date, str):
            try:
                s_date = datetime.date.fromisoformat(s_date[:10])
            except ValueError:
                continue
        if s_date and hasattr(s_date, 'day'):
            w_idx = (s_date.day - 1) // 7
            w_name = f'Week {w_idx + 1}'
            if w_name in weekly_chart_data:
                weekly_chart_data[w_name]['sales'] += float(s.equivalent_sacks_sold)
                
    w_colls_list = [weekly_chart_data[w]['colls'] for w in weeks_list]
    w_sales_list = [weekly_chart_data[w]['sales'] for w in weeks_list]

    # 5. Bran Recovery (Filtered)
    brand_qs = BrandSale.objects.all()
    if date_from_obj: brand_qs = brand_qs.filter(date__gte=date_from_obj)
    if date_to_obj:   brand_qs = brand_qs.filter(date__lte=date_to_obj)
    
    brand_revenue = float(brand_qs.aggregate(t=Sum('total_amount'))['t'] or 0)
    brand_received = float(brand_qs.aggregate(t=Sum('amount_cash'))['t'] or 0) + float(brand_qs.aggregate(t=Sum('amount_transfer'))['t'] or 0)
    brand_outstanding = max(0, brand_revenue - brand_received)

    # Product Sales Mix (Maize vs Wheat)
    from sales.models import SalesResult
    prod_mix_qs = SalesResult.objects.all()
    if date_from_obj: prod_mix_qs = prod_mix_qs.filter(date__gte=date_from_obj)
    if date_to_obj:   prod_mix_qs = prod_mix_qs.filter(date__lte=date_to_obj)
    
    mix_data = {'maize': 0.0, 'wheat': 0.0}
    for r in prod_mix_qs:
        mix_data[r.material_type] += float(r.equivalent_sacks_sold)
    
    product_labels = [k.title() for k in mix_data.keys()]
    product_data = list(mix_data.values())


    context = {
        'current_user': user,
        'dirty_maize': dirty_maize,
        'clean_maize': clean_maize,
        'fg_maize': fg_maize,
        'dirty_wheat': dirty_wheat,
        'clean_wheat': clean_wheat,
        'fg_wheat': fg_wheat,
        'sm_holdings': sm_holdings,
        'top_sps': top_sps,
        'months_data': months_list,
        'colls_data': colls_list,
        'sales_data': sales_list,
        'weeks_data': weeks_list,
        'w_colls_data': w_colls_list,
        'w_sales_data': w_sales_list,
        'brand_revenue': brand_revenue,
        'brand_received': brand_received,
        'brand_outstanding': brand_outstanding,
        'product_labels_data': product_labels,
        'product_data_data': product_data,
        'this_year': this_year,
        'this_month_name': today.strftime('%B'),
        'f_from': f_from, 'f_to': f_to,
        'active_range': range_type,
        'total_inventory_value': total_inventory_value,
        'inv_maize': inv_maize,
        'inv_wheat': inv_wheat,
    }

    return render(request, 'reports/md_insights.html', context)


@role_required('manager', 'md')
def md_ledger(request):
    """
    Dedicated ledger view for the MD with hierarchical drill-down:
    Roles -> Staff Members -> Individual Records.
    Excludes technical logins/logouts.
    """
    user = get_current_user(request)
    
    # 1. Drill-down parameters
    f_role = request.GET.get('role_filter', '')
    f_user = request.GET.get('user_id', '')
    
    # 2. Standardized Intelligence Window
    from django.utils import timezone
    from datetime import timedelta
    range_type = request.GET.get('range', 'month')
    now = timezone.now()
    
    start_date = None
    end_date = now.date()

    if range_type == 'week':
        start_date = (now - timedelta(days=now.weekday())).date()
    elif range_type == 'year':
        start_date = now.replace(month=1, day=1).date()
    elif range_type == 'all':
        start_date = None
        end_date = None
    else: # Default: month
        start_date = now.replace(day=1).date()

    # Manual Overrides
    f_from = request.GET.get('date_from', '')
    f_to = request.GET.get('date_to', '')
    if f_from: 
        try: start_date = datetime.date.fromisoformat(f_from)
        except: pass
    if f_to: 
        try: end_date = datetime.date.fromisoformat(f_to)
        except: pass
    
    f_search = request.GET.get('search', '').strip()

    excluded_actions = ['LOGIN', 'LOGOUT', 'IMPERSONATE_START', 'IMPERSONATE_STOP']
    
    # Establish base logs with role-based restriction
    base_logs = AuditLog.objects.exclude(action__in=excluded_actions)
    if user.role == 'manager':
        base_logs = base_logs.exclude(user_role='md')
    
    # Pre-fetch roles
    ROLE_MAP = {
        'store_officer': 'Store Officer',
        'production_officer': 'Production Officer',
        'sales_manager': 'Sales Manager',
        'manager': 'General Manager',
        'md': 'Managing Director',
    }
    
    context = {
        'current_user': user,
        'f_role': f_role,
        'f_user': f_user,
        'f_from': f_from,
        'f_to': f_to,
        'f_search': f_search,
        'role_map': ROLE_MAP,
        'active_range': range_type,
    }

    if not f_role and not f_user:
        # LEVEL 1: Select a Role
        raw_roles = base_logs.values_list('user_role', flat=True).distinct().order_by('user_role')
        context['available_roles'] = [(r, ROLE_MAP.get(r, r.replace('_', ' ').title())) for r in raw_roles if r]
        context['view_level'] = 'roles'
        
    elif f_role and not f_user:
        # LEVEL 2: Select a Staff Member in that role
        context['staff_members'] = base_logs.filter(user_role=f_role).values('user_id', 'user_name').distinct().order_by('user_name')
        context['role_name'] = ROLE_MAP.get(f_role, f_role.replace('_', ' ').title())
        context['view_level'] = 'staff'
        
    else:
        # LEVEL 3: View Records for a specific user
        logs = base_logs.filter(user_id=f_user).order_by('-timestamp')
        
        # Apply Intelligence Window / Manual Filters
        if start_date:
            logs = logs.filter(timestamp__date__gte=start_date)
        if end_date:
            logs = logs.filter(timestamp__date__lte=end_date)
        if f_search:
            from django.db.models import Q
            logs = logs.filter(Q(description__icontains=f_search) | Q(action__icontains=f_search))

        # Add friendly names and enrich with current status
        staff_name = "Unknown Staff"
        staff_role = "Unknown Role"
        
        # Pre-fetch statuses to avoid N+1 queries for the same object
        # We'll just do simple fetching for now as the ledger is usually filtered to one person anyway.
        for l in logs:
            l.friendly_action = l.action.replace('_', ' ').title()
            staff_name = l.user_name
            staff_role = ROLE_MAP.get(l.user_role, l.user_role.replace('_', ' ').title())
            
            # Enrich with real-time status if it's a "handshake" object
            if l.object_type and l.object_id:
                try:
                    obj = None
                    if l.object_type == 'SalesManagerCollection':
                        from sales.models import SalesManagerCollection
                        obj = SalesManagerCollection.objects.filter(pk=l.object_id).first()
                    elif l.object_type == 'FinishedGoodsReceipt':
                        from finished_store.models import FinishedGoodsReceipt
                        obj = FinishedGoodsReceipt.objects.filter(pk=l.object_id).first()
                    elif l.object_type == 'SalesManagerPayment':
                        from sales.models import SalesManagerPayment
                        obj = SalesManagerPayment.objects.filter(pk=l.object_id).first()
                    elif l.object_type == 'DirectSalePayment':
                        from sales.models import DirectSalePayment
                        obj = DirectSalePayment.objects.filter(pk=l.object_id).first()
                    
                    if obj and hasattr(obj, 'status'):
                        l.current_status = obj.status.replace('_', ' ').title()
                except:
                    pass

        context['logs'] = logs
        context['staff_name'] = staff_name
        context['staff_role'] = staff_role
        context['view_level'] = 'records'

    return render(request, 'reports/md_ledger.html', context)


@role_required('manager', 'md')
def record_monthly_snapshot(request):
    """
    MD/Manager-triggered closing of the month.
    Aggregates all company balances and saves a permanent snapshot.
    """
    user = get_current_user(request)
    now = datetime.datetime.now()
    
    # Default to previous month if today is early in the month, or current month
    if now.day <= 5:
        prev = now.replace(day=1) - datetime.timedelta(days=1)
        default_year, default_month = prev.year, prev.month
    else:
        default_year, default_month = now.year, now.month

    # Get from POST or use defaults
    try:
        year = int(request.POST.get('year', default_year))
        month = int(request.POST.get('month', default_month))
    except (ValueError, TypeError):
        year, month = default_year, default_month

    # --- AGGREGATE DATA ---
    from clean_store.views import _get_clean_store_balance
    from finished_store.views import _fg_balance
    from sales.views import get_sm_debt, get_sm_goods_holding, get_sm_money_outstanding, get_gm_goods_holding, get_company_goods_holding
    from production.views import get_sacks_in_hand, get_sacks_in_transit
    from sales.models import CompanyRetailLedger, DirectSalePayment
    from procurement.models import RawMaterialReceipt, RawMaterialIssuance

    # 1. Store
    from procurement.views import _get_raw_store_balance
    dirty_maize = _get_raw_store_balance('maize')

    dirty_wheat = _get_raw_store_balance('wheat')

    clean_maize = _get_clean_store_balance('maize')
    clean_wheat = _get_clean_store_balance('wheat')

    # 2. Production
    total_maize_hand = 0
    total_wheat_hand = 0
    total_maize_transit = 0
    total_wheat_transit = 0
    
    prod_officers = User.objects.filter(role='production_officer', status='active')
    for po in prod_officers:
        total_maize_hand += get_sacks_in_hand(po, 'maize')
        total_wheat_hand += get_sacks_in_hand(po, 'wheat')
        total_maize_transit += get_sacks_in_transit(po, 'maize')
        total_wheat_transit += get_sacks_in_transit(po, 'wheat')

    # Monthly production activity
    prod_m_milled = MillingBatch.objects.filter(material_type='maize', date__year=year, date__month=month).aggregate(
        t=Sum('bags_milled_new') + Sum('outstanding_bags_milled')
    )['t'] or 0
    prod_w_milled = MillingBatch.objects.filter(material_type='wheat', date__year=year, date__month=month).aggregate(
        t=Sum('bags_milled_new') + Sum('outstanding_bags_milled')
    )['t'] or 0
    prod_m_pack = PackagingBatch.objects.filter(material_type='maize', date__year=year, date__month=month).aggregate(t=Sum('qty_10kg'))['t'] or 0
    prod_w_pack = PackagingBatch.objects.filter(material_type='wheat', date__year=year, date__month=month).aggregate(t=Sum('qty_10kg'))['t'] or 0

    # 3. FG Store
    fg_m_10kg = _fg_balance('maize', '10kg')
    fg_w_10kg = _fg_balance('wheat', '10kg')

    # 4. Sales Manager
    sm_m_holding = 0
    sm_w_holding = 0
    sm_money_out = 0
    for sm in User.objects.filter(role='sales_manager', status='active'):
        sm_m_holding += get_sm_goods_holding(sm, 'maize')
        sm_w_holding += get_sm_goods_holding(sm, 'wheat')
        sm_money_out += float(get_sm_debt(sm))

    # 5. GM
    gm_m_hand = get_gm_goods_holding('maize')
    gm_w_hand = get_gm_goods_holding('wheat')
    gm_ret_m = CompanyRetailLedger.objects.filter(material_type='maize').aggregate(t=Sum('pieces_changed'))['t'] or 0
    gm_ret_w = CompanyRetailLedger.objects.filter(material_type='wheat').aggregate(t=Sum('pieces_changed'))['t'] or 0
    
    ds_out = 0
    ds_qs = DirectSalePayment.objects.filter(status__in=['completed', 'confirmed'])
    for ds in ds_qs:
        ds_out += float(ds.outstanding)

    # --- SAVE SNAPSHOT ---
    with transaction.atomic():
        snapshot, created = MonthlySnapshot.objects.update_or_create(
            year=year, month=month,
            defaults={
                'clean_maize_bags': int(clean_maize),
                'clean_wheat_bags': int(clean_wheat),
                'dirty_maize_bags': int(dirty_maize),
                'dirty_wheat_bags': int(dirty_wheat),
                'prod_maize_hand': int(total_maize_hand),
                'prod_wheat_hand': int(total_wheat_hand),
                'prod_maize_transit': int(total_maize_transit),
                'prod_wheat_transit': int(total_wheat_transit),
                'prod_maize_milled_bags': int(prod_m_milled),
                'prod_wheat_milled_bags': int(prod_w_milled),
                'prod_maize_packaged_sacks': int(prod_m_pack),
                'prod_wheat_packaged_sacks': int(prod_w_pack),
                'fg_maize_10kg': int(fg_m_10kg),
                'fg_wheat_10kg': int(fg_w_10kg),
                'sm_maize_holding': int(sm_m_holding),
                'sm_wheat_holding': int(sm_w_holding),
                'sm_money_outstanding': sm_money_out,
                'gm_maize_hand': int(gm_m_hand),
                'gm_wheat_hand': int(gm_w_hand),
                'gm_retail_pieces_maize': int(gm_ret_m),
                'gm_retail_pieces_wheat': int(gm_ret_w),
                'gm_direct_sale_outstanding': ds_out,
                'recorded_by': user,
            }
        )

        # --- LOG TO LEDGER ---
        import calendar
        month_name = calendar.month_name[month]
        # GM owed: direct-sale money not sent to MD + Sales
        # Manager + bran money with the GM not sent to MD (unsold GM
        # packs never debt; sent-unconfirmed is Pending separate).
        from operations.website_balances import owed_breakdown
        _owed = owed_breakdown()
        gm_debt = float(_owed['general_manager'])
        gm_direct_not_sent = float(_owed['direct_not_yet_sent'])
        gm_manager_not_sent = float(_owed['manager_not_yet_sent'])
        gm_bran_not_sent = float(_owed.get('bran_not_yet_sent') or 0)
        gm_pending_all = float(_owed['gm_to_md_pending'])

        description = (
            f"COMPANY-WIDE MONTH-END CLOSING RECORD: {month_name} {year}. | "
            f"PRODUCTION: Maize {total_maize_hand} Hand/{total_maize_transit} Transit, Wheat {total_wheat_hand} Hand/{total_wheat_transit} Transit. | "
            f"STORE: Maize {clean_maize} Clean/{dirty_maize} Dirty, Wheat {clean_wheat} Clean/{dirty_wheat} Dirty. | "
            f"SALES: Sacks Holding {sm_m_holding + sm_w_holding}, Money Owed ₦{sm_money_out:,.2f}. | "
            f"GM: Sacks {gm_m_hand + gm_w_hand}, Direct Sales Not Yet Sent ₦{gm_direct_not_sent:,.2f}, Sales Manager Money Not Yet Sent ₦{gm_manager_not_sent:,.2f}, Bran Not Yet Sent ₦{gm_bran_not_sent:,.2f}, Pending ₦{gm_pending_all:,.2f}, Owed ₦{gm_debt:,.2f}."
        )
        from audit.utils import log_action
        log_action(request, user, 'REPORTS', 'MONTHLY_SNAPSHOT', description, 'MonthlySnapshot', snapshot.pk)

    messages.success(request, f"Company-wide monthly snapshot for {month_name} {year} has been successfully recorded into the ledger.")
    return HttpResponseRedirect(request.META.get('HTTP_REFERER', '/reports/dashboard/'))


@role_required('manager', 'md')
def dashboard(request):
    """GM/MD home: the things they use, with key numbers. The GM gets
    six items; the MD also gets Oversight (procurement, money, staff
    and prices). Procurement is not here — it belongs to the
    Procurement Officer. Profit is not here — it was removed
    from the platform.
    """
    from sales.models import DirectSalePayment, SalesManagerPayment
    from finished_store.models import WarehouseDelivery
    from django.utils import timezone
    user = get_current_user(request)
    if user is None:
        return HttpResponseRedirect('/')
    from commerce.models import MoneyHandover
    my_money_reviews = MoneyHandover.objects.filter(recipient=user, status__in=['pending', 'review']).count()
    pending_sales = DirectSalePayment.objects.filter(status='pending_md').count() if user.role == 'md' else None
    from accounts.mixins import effective_legacy_roles
    _is_gm = 'manager' in effective_legacy_roles(user)
    pending_payments = SalesManagerPayment.objects.filter(status='pending_gm').count() if _is_gm else None
    owing = DirectSalePayment.objects.filter(status__in=['completed', 'confirmed'], balance__gt=0)
    outstanding_count = owing.count()
    outstanding_total = sum(float(s.balance) for s in owing)
    week_start, _week_end = _week_bounds(timezone.localdate())
    deliveries_week = WarehouseDelivery.objects.filter(date__gte=week_start).count()
    sales_week = DirectSalePayment.objects.filter(date__gte=week_start)
    cash_week = sum(s.total_received for s in sales_week)
    from api_v1.custody import custody_payload
    from operations.website_balances import owed_breakdown
    return render(request, 'rebuild/overview.html', {
        'owed': owed_breakdown(),
        'current_user': user, 'today': timezone.localdate(),
        # Covering GM (incl. vacant GM) sees GM balances: money
        # in hand = direct + manager + bran Available.
        'custody': custody_payload(
            user, role_override='gm' if _is_gm and user.role != 'manager' else None),
        'is_gm': _is_gm,
        'pending_sales': pending_sales,
        'pending_payments': pending_payments,
        'my_money_reviews': my_money_reviews,
        'outstanding_count': outstanding_count,
        'outstanding_total': outstanding_total,
        'deliveries_week': deliveries_week,
        'sales_week_count': sales_week.count(),
        'cash_week': cash_week,
    })


# ─────────────────────────────────────────────────────────────────────────────
# WEEKLY SUMMARY, REPORTS INDEX, NO-ACTIVITY (MD/GM request, Nov 2026)
# ─────────────────────────────────────────────────────────────────────────────

@role_required('manager', 'md')
def reports_index(request):
    """Plain-language list of every report, so each piece of work is
    easy to find. MD-only items (Staff, Prices & costs) are listed too
    — they are still reachable, just not in the main menu."""
    from sales.models import DirectSalePayment
    from finished_store.models import WarehouseDelivery
    from django.utils import timezone
    user = get_current_user(request)
    owing = DirectSalePayment.objects.filter(status__in=['completed', 'confirmed'], balance__gt=0)
    week_start, _week_end = _week_bounds(timezone.localdate())
    return render(request, 'reports/index.html', {
        'current_user': user,
        'outstanding_count': owing.count(),
        'outstanding_total': sum(float(s.balance) for s in owing),
        'deliveries_week': WarehouseDelivery.objects.filter(date__gte=week_start).count(),
        'pending_sales': DirectSalePayment.objects.filter(status='pending_md').count() if user.role == 'md' else 0,
    })


def _week_bounds(today):
    """The company week ends on Saturday: Sunday to Saturday.

    The MD and GM review the weekly summary on Friday (the week so
    far) and Saturday (the full week)."""
    start = today - datetime.timedelta(days=(today.weekday() + 1) % 7)
    return start, start + datetime.timedelta(days=6)


@role_required('manager', 'md')
def weekly_summary(request):
    """One plain-language page for the week ending Saturday:
    sales and cash received, who still owes, deliveries per warehouse,
    key stock movements, what each staff member did, and which staff
    submitted daily records. `?week=YYYY-MM-DD` picks a past week
    (any day in that week; the week ends on its Saturday)."""
    from sales.models import DirectSalePayment, DirectSaleFollowUpPayment
    from finished_store.models import WarehouseDelivery
    from procurement.models import RawMaterialReceipt, RawMaterialIssuance
    from cleaning.models import CleanRawReceipt
    from production.models import MillingBatch, PackagingBatch
    from finished_store.models import FinishedGoodsReceipt, FinishedGoodsIssuance
    from django.utils import timezone
    user = get_current_user(request)
    today = timezone.localdate()
    _current_start, current_end = _week_bounds(today)
    week_end = current_end
    raw = request.GET.get('week')
    if raw:
        try:
            picked = datetime.date.fromisoformat(raw)
        except ValueError:
            picked = None
        if picked is not None:
            week_end = _week_bounds(picked)[1]
            if week_end > current_end:
                week_end = current_end
    week_start = week_end - datetime.timedelta(days=6)

    # 1. Sales recorded and cash received this week
    sales = DirectSalePayment.objects.filter(date__gte=week_start, date__lte=week_end)
    sales_count = sales.count()
    sales_total = sum(float(s.total_sale_value) for s in sales)
    cash_received = sum(s.total_received for s in sales)

    # 2. Outstanding balances (all confirmed sales, not just this week)
    owing = DirectSalePayment.objects.filter(status__in=['completed', 'confirmed'], balance__gt=0).order_by('date')
    outstanding_total = sum(float(s.balance) for s in owing)

    # 3. Deliveries per warehouse this week
    deliveries = WarehouseDelivery.objects.filter(date__gte=week_start, date__lte=week_end)
    per_warehouse = deliveries.values('warehouse_name').annotate(
        count=Count('id'), qty=Sum('quantity'),
    ).order_by('warehouse_name')
    deliveries_total = deliveries.aggregate(t=Sum('quantity'))['t'] or 0

    # 4. Key stock movements this week (records dated in the week)
    def _tot(qs, field):
        return qs.aggregate(t=Sum(field))['t'] or 0
    # Real lane (bag_stock/commerce) first: this is the live record.
    # Legacy-lane rows are labelled as such and never added to the
    # real-lane figures.
    from bag_stock.models import (CleaningJob, CleaningReturn,
        ProductionTransfer, MillingRecord, PackagingRecord,
        FinishedHandover, SalesGoodsHandover)
    from commerce.models import ReportedSale, MoneyHandover, MoneyHandoverReceipt
    _wk = dict(date__gte=week_start, date__lte=week_end)
    movements = [
        ('Bags sent for cleaning', _tot(CleaningJob.objects.filter(**_wk), 'issued_bags')),
        ('Clean bags received back', _tot(CleaningReturn.objects.filter(**_wk), 'clean_bags')),
        ('Clean bags handed to production (accepted)', _tot(ProductionTransfer.objects.filter(status='accepted', **_wk), 'bags')),
        ('Bags milled', _tot(MillingRecord.objects.filter(**_wk), 'bags')),
        ('Packs packaged', _tot(PackagingRecord.objects.filter(**_wk), 'packs')),
        ('Finished packs received by finished store', _tot(FinishedHandover.objects.filter(**_wk), 'received_packs')),
        ('Packs handed to sales manager (received)', _tot(SalesGoodsHandover.objects.filter(status='received', **_wk), 'packs')),
        ('Packs sold by sales manager', _tot(ReportedSale.objects.filter(**_wk), 'packs')),
        ('Sales value reported by sales manager', _tot(ReportedSale.objects.filter(**_wk), 'total')),
        ('Money handovers sent to GM', _tot(MoneyHandover.objects.filter(route='sales_to_gm', **_wk), 'amount')),
        ('Money handovers sent to MD', _tot(MoneyHandover.objects.filter(route='gm_to_md', **_wk), 'amount')),
        ('Money confirmed received (handovers)', _tot(MoneyHandoverReceipt.objects.filter(created_at__date__gte=week_start, created_at__date__lte=week_end), 'amount')),
        ('Raw materials received (bags)', _tot(RawMaterialReceipt.objects.filter(**_wk), 'num_bags')),
        ('Legacy records: raw issued to cleaning (bags)', _tot(RawMaterialIssuance.objects.filter(**_wk), 'num_bags_issued')),
        ('Legacy records: clean bags received (bags)', _tot(CleanRawReceipt.objects.filter(**_wk), 'num_bags')),
        ('Legacy records: bags milled', _tot(MillingBatch.objects.filter(**_wk), 'bags_milled_new')),
        ('Legacy records: sacks packaged (10kg)', _tot(PackagingBatch.objects.filter(**_wk), 'qty_10kg')),
        ('Legacy records: finished sacks received into store', _tot(FinishedGoodsReceipt.objects.filter(**_wk), 'qty_received')),
        ('Legacy records: finished sacks issued from store', _tot(FinishedGoodsIssuance.objects.filter(**_wk), 'qty_issued')),
    ]

    # 5. Staff performance: what each person did this week — what they
    # sold, what they milled, what they packaged, what came in.
    performance = []
    for person in User.objects.filter(status='active').order_by('full_name'):
        person_sales = DirectSalePayment.objects.filter(
            date__gte=week_start, date__lte=week_end, recorded_by=person)
        sales_n = person_sales.count()
        milled = _tot(MillingBatch.objects.filter(
            date__gte=week_start, date__lte=week_end, production_officer=person), 'bags_milled_new')
        packaged = _tot(PackagingBatch.objects.filter(
            date__gte=week_start, date__lte=week_end, production_officer=person), 'qty_10kg')
        raw_received = _tot(RawMaterialReceipt.objects.filter(
            date__gte=week_start, date__lte=week_end, received_by=person), 'num_bags')
        person_deliveries = WarehouseDelivery.objects.filter(
            date__gte=week_start, date__lte=week_end, recorded_by=person)
        if not (sales_n or milled or packaged or raw_received or person_deliveries.exists()):
            continue
        performance.append({
            'person': person,
            'sales_count': sales_n,
            'sales_value': sum(float(s.total_sale_value) for s in person_sales),
            'cash': sum(s.total_received for s in person_sales),
            'milled': milled,
            'packaged': packaged,
            'raw_received': raw_received,
            'deliveries_count': person_deliveries.count(),
            'deliveries_qty': _tot(person_deliveries, 'quantity'),
        })

    # 6. Daily records: who submitted and who is missing.
    # A day counts as submitted when the staff member has any audit-log
    # entry that day — including an explicit "No activity today" entry.
    staff = User.objects.filter(status='active').order_by('full_name')
    last_day = min(today, week_end)
    days = [week_start + datetime.timedelta(days=i) for i in range(7)
            if week_start + datetime.timedelta(days=i) <= last_day]
    rows = []
    for person in staff:
        active_days = set(
            AuditLog.objects.filter(user_id=person.pk, timestamp__date__gte=week_start, timestamp__date__lte=last_day)
            .values_list('timestamp__date', flat=True)
        )
        missing = [d for d in days if d not in active_days]
        rows.append({
            'person': person,
            'submitted': len(days) - len(missing),
            'missing': missing,
            'is_missing': bool(missing),
        })
    missing_staff = [r for r in rows if r['is_missing']]

    return render(request, 'reports/weekly_summary.html', {
        'current_user': user,
        'week_start': week_start, 'week_end': week_end, 'today': today,
        'is_current_week': week_end == current_end,
        'prev_week_end': week_end - datetime.timedelta(days=7),
        'next_week_end': week_end + datetime.timedelta(days=7),
        'sales_count': sales_count, 'sales_total': sales_total,
        'cash_received': cash_received,
        'owing': owing, 'outstanding_total': outstanding_total,
        'per_warehouse': per_warehouse, 'deliveries_total': deliveries_total,
        'movements': movements,
        'performance': performance,
        'staff_rows': rows, 'missing_staff': missing_staff,
        'day_labels': [d.strftime('%a %d %b') for d in days],
    })


def _production_officer_clean_balance(user, material_type):
    """Clean bags in a production officer's hands: the custody
    holding (ProductionHolding), not old-record sums."""
    from bag_stock.models import ProductionHolding
    row = ProductionHolding.objects.filter(
        officer=user, material=material_type).first()
    return row.bags if row else 0


@role_required('md')
def oversight(request):
    """MD-only hub: everything the MD oversees in one page —
    procurement records (read-only), money, staff and prices.
    The MD is the oversight and controller of the company, so
    these links live here instead of being hidden. The GM does
    not get this page. The holdings section shows what is in each
    staff member's hands, so the MD knows without going to the
    factory."""
    from sales.models import DirectSalePayment
    from sales.views import (
        get_sm_goods_holding, get_sm_money_outstanding,
        get_gm_goods_holding, get_gm_direct_money_outstanding,
        get_bran_balance,
    )
    from procurement.views import _get_raw_store_balance
    from clean_store.views import _get_clean_store_balance
    from finished_store.views import _fg_balance
    from bag_stock.models import PowderHolding, FinishedProductionStock
    user = get_current_user(request)
    owing = DirectSalePayment.objects.filter(status__in=['completed', 'confirmed'], balance__gt=0)

    # ── Who has what ──
    holdings = []
    holdings.append({
        'who': 'Raw store (GM / raw store officer)', 'what': 'Raw bags in store',
        'detail': f"Maize { _get_raw_store_balance('maize')} bags · Wheat {_get_raw_store_balance('wheat')} bags",
        'link': 'procurement:dashboard',
    })
    holdings.append({
        'who': 'Clean store', 'what': 'Clean bags in store',
        'detail': f"Maize {_get_clean_store_balance('maize')} bags · Wheat {_get_clean_store_balance('wheat')} bags",
        'link': 'clean_store:dashboard',
    })
    # Cleaner: bags issued for cleaning, not yet received back.
    # One row per cleaner. The old records spell one cleaner's name two
    # ways (Abdullahi / Abdullahhi) — the MD confirmed it is one person,
    # so both spellings count under Abdullahi. Grouped aggregates keep
    # this to two queries; a per-name distinct() repeats rows on
    # PostgreSQL when the model has a default ordering.
    def _cleaner_name(name):
        if not name:
            return ''
        return 'Abdullahi' if name in ('Abdullahi', 'Abdullahhi') else name

    issued_by = {}
    for row in (RawMaterialIssuance.objects.order_by()
                .values('issued_to').annotate(t=Sum('num_bags_issued'))):
        key = _cleaner_name(row['issued_to'])
        if key:
            issued_by[key] = issued_by.get(key, 0) + (row['t'] or 0)
    received_by = {}
    for row in (CleanRawReceipt.objects.order_by()
                .values('raw_issuance__issued_to').annotate(t=Sum('num_bags'))):
        key = _cleaner_name(row['raw_issuance__issued_to'])
        if key:
            received_by[key] = received_by.get(key, 0) + (row['t'] or 0)
    for key in sorted(issued_by):
        in_hand = issued_by[key] - received_by.get(key, 0)
        if in_hand > 0:
            holdings.append({
                'who': f'Cleaner — {key}', 'what': 'Bags out for cleaning (old records)',
                'detail': f'{in_hand} bags issued, not yet received back (old records)',
                'link': 'clean_store:list',
            })
    # Production officers: clean bags, powder, finished packs.
    for po in User.objects.filter(role='production_officer', status='active').order_by('full_name'):
        clean_m = _production_officer_clean_balance(po, 'maize')
        clean_w = _production_officer_clean_balance(po, 'wheat')
        powder = PowderHolding.objects.filter(officer=po).aggregate(t=Sum('kg'))['t'] or 0
        packs = FinishedProductionStock.objects.filter(officer=po).aggregate(t=Sum('packs'))['t'] or 0
        if clean_m or clean_w or powder or packs:
            holdings.append({
                'who': f'Production — {po.full_name}', 'what': 'Clean bags, powder, finished packs',
                'detail': (f'Clean bags: maize {clean_m} · wheat {clean_w} · '
                           f'Powder: {powder} kg · Finished packs not yet sent: {packs}'),
                'link': 'operations:production_home',
            })
    holdings.append({
        'who': 'Finished store', 'what': 'Finished sacks in store',
        'detail': (f"Maize 10kg: {_fg_balance('maize', '10kg')} sacks · "
                   f"Wheat 10kg: {_fg_balance('wheat', '10kg')} sacks"),
        'link': 'finished_store:dashboard',
    })
    # Sales managers: sacks in hand + money to send.
    for sm in User.objects.filter(role='sales_manager', status='active').order_by('full_name'):
        maize_h = get_sm_goods_holding(sm, 'maize')
        wheat_h = get_sm_goods_holding(sm, 'wheat')
        money_out = get_sm_money_outstanding(sm)
        if maize_h or wheat_h or money_out:
            holdings.append({
                'who': f'Sales manager — {sm.full_name}', 'what': 'Sacks in hand + money to send',
                'detail': (f'Maize {maize_h} sacks · Wheat {wheat_h} sacks · '
                           f'Money to send to the company: ₦{money_out:,.0f}'),
                'link': 'sales:sm_report',
                'link_args': {'sm': sm.pk},
            })
    # GM: company goods in hand + money to remit.
    gm_holding_m = get_gm_goods_holding('maize')
    gm_holding_w = get_gm_goods_holding('wheat')
    # Money to remit = GM owed (direct + Sales Manager money not
    # yet sent to MD); unsold GM packs and bran are not in it.
    from operations.website_balances import owed_breakdown as _owed_bd
    gm_money = float(_owed_bd()['general_manager'])
    holdings.append({
        'who': 'GM — company direct sales', 'what': 'Company sacks in hand + money to remit',
        'detail': (f'Maize {gm_holding_m} sacks · Wheat {gm_holding_w} sacks · '
                   f'Money to remit to the company: ₦{gm_money:,.0f}'),
        'link': 'sales:list_direct_sales',
    })
    holdings.append({
        'who': 'Bran (raw store)', 'what': 'Bran sacks on hand',
        'detail': (f"Maize {get_bran_balance('maize')} sacks · "
                   f"Wheat {get_bran_balance('wheat')} sacks on hand"),
        'link': 'reports:bran_sales',
    })

    from operations.website_balances import owed_breakdown
    return render(request, 'reports/oversight.html', {
        'owed': owed_breakdown(),
        'current_user': user,
        'pending_sales': DirectSalePayment.objects.filter(status='pending_md').count(),
        'outstanding_count': owing.count(),
        'outstanding_total': sum(float(s.balance) for s in owing),
        'holdings': holdings,
    })


def report_no_activity(request):
    """Any staff member records explicitly that they had no work to
    record today. It is saved as an audit entry, so the weekly summary
    counts the day as submitted instead of missing."""
    from audit.utils import log_action
    from django.utils import timezone
    user = get_current_user(request)
    if not user:
        return HttpResponseRedirect('/')
    today = timezone.localdate()
    already = AuditLog.objects.filter(
        user_id=user.pk, timestamp__date=today,
        module='daily', action='NO_ACTIVITY',
    ).exists()
    if already:
        messages.info(request, 'You already recorded no activity for today.')
    else:
        log_action(request, user, 'daily', 'NO_ACTIVITY',
                   f'{user.full_name} reported no activity today.')
        messages.success(request, 'Recorded: no activity today.')
    referer = request.META.get('HTTP_REFERER', '')
    if referer.startswith('/'):
        return redirect(referer)
    return redirect('dashboard')
