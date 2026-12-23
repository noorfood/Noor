from django.contrib import admin
from django.urls import path, include
from accounts import views as acc_views
from api_v1 import web_views as decisions_views

urlpatterns = [
    path('', acc_views.login_view, name='login'),
    path('logout/', acc_views.logout_view, name='logout'),
    path('dashboard/', acc_views.dashboard_redirect, name='dashboard'),
    path('decisions/', decisions_views.decisions_home, name='decisions_home'),
    path('staff/', include('accounts.urls', namespace='accounts')),
    path('work/sales/', include('commerce.urls', namespace='commerce')),
    path('work/', include('operations.urls', namespace='operations')),
    path('procurement/', include('procurement.urls', namespace='procurement')),
    path('cleaning/', include('cleaning.urls', namespace='cleaning')),
    path('clean-store/', include('clean_store.urls', namespace='clean_store')),
    path('production/', include('production.urls', namespace='production')),
    path('finished-store/', include('finished_store.urls', namespace='finished_store')),
    path('sales/', include('sales.urls', namespace='sales')),
    path('reconciliation/', include('reconciliation.urls', namespace='reconciliation')),
    path('pricing/', include('pricing.urls', namespace='pricing')),
    path('audit/', include('audit.urls', namespace='audit')),
    path('reports/', include('reports.urls', namespace='reports')),
    path('admin/', admin.site.urls),
    path('', include('api_v1.urls')),
    path('masterdata/', include('masterdata.urls')),
    path('receipts/', include('ledger.urls')),
]
