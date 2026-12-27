from django.urls import path
from django.views.generic import RedirectView
from sales import views

app_name = 'sales'

urlpatterns = [
    # ── Dashboard ──────────────────────────────────────────────────────────
    path('dashboard/', views.dashboard, name='dashboard'),

    # ── SalesPerson management ─────────────────────────────────────────────
    path('salespersons/', views.list_salespersons, name='salespersons'),
    path('salespersons/add/', views.add_salesperson, name='add_salesperson'),

    # ── SM Collections (FG Store → Sales Manager) ──────────────────────────
    path('collections/', views.list_sm_collections, name='list_collections'),
    path('collections/<int:collection_id>/acknowledge/', views.acknowledge_collection, name='acknowledge_collection'),

    # ── SP Distribution & Performance Tracking (no financial impact) ────────
    path('distribution/new/', views.record_distribution, name='record_distribution'),
    path('sales-result/new/', views.record_sales_result, name='record_sales_result'),
    path('sp-performance/', views.sp_performance, name='sp_performance'),
    path('corrections/', views.list_sales_corrections, name='list_sales_corrections'),
    path('corrections/new/', views.request_sales_correction_view, name='request_sales_correction'),
    path('corrections/<int:pk>/', views.sales_correction_detail, name='sales_correction_detail'),
    path('salespersons/<int:sp_id>/history/', views.sp_detail, name='sp_detail'),

    # ── SM Payments (SM sends money → GM confirms) ─────────────────────────
    path('sm-payment/new/', views.record_sm_payment, name='record_sm_payment'),
    path('sm-payment/<int:payment_id>/confirm/', views.confirm_sm_payment, name='confirm_sm_payment'),
    path('sm-payments/', views.list_sm_payments, name='list_sm_payments'),

    # ── Outstanding balances (SM level) ────────────────────────────────────
    path('outstanding/', views.outstanding_view, name='outstanding'),

    # ── Direct-sale outstanding balances (customers who still owe) ────────
    path('direct-sales/outstanding/', views.outstanding_balances, name='outstanding_balances'),
    path('direct-sales/outstanding/<int:pk>/', views.outstanding_customer, name='outstanding_customer'),

    # ── Company Direct Sales & Bran ─────────────────────────────────────
    # Legacy direct-completed bran sale closed: bran is recorded by
    # the raw store and confirmed by the GM (operations bran screen),
    # same as the app. Name kept so old links land there.
    path('bran-sale/new/', RedirectView.as_view(pattern_name='operations:bran_home', permanent=False), name='record_bran_sale'),
    path('bran-receipt/new/', views.record_bran_receipt, name='record_bran_receipt'),
    path('report/', views.sm_report, name='sm_report'),
    
    # ── GM Factory-Gate Direct Sales & MD Confirmation ─────────────────────
    path('direct-sale/new/', views.record_direct_sale, name='record_direct_sale'),
    path('direct-sales/', views.list_direct_sales, name='list_direct_sales'),
    path('direct-sale/<int:pk>/confirm/', views.md_confirm_direct_sale, name='md_confirm_direct_sale'),

    # ── GM Remittance (GM sends money → MD confirms) ────────────────────────
    path('gm-remittance/new/', views.record_gm_remittance, name='record_gm_remittance'),
    path('gm-remittance/<int:remittance_id>/confirm/', views.confirm_gm_remittance, name='confirm_gm_remittance'),
    path('gm-remittances/', views.list_gm_remittances, name='list_gm_remittances'),

    # ── Legacy routes (historical SalesRecord / SalesPayment viewing) ──────
    path('list/', views.list_sales, name='list'),
    path('<int:sale_id>/receipt/', views.sale_receipt, name='receipt'),
    path('<int:sale_id>/payment/', views.record_payment, name='record_payment'),
]
