from django.urls import path
from . import views
from . import parity_views
app_name = 'operations'
urlpatterns = [
path('balance/',parity_views.balance_history,name='balance_history'),
path('bran/',parity_views.bran_home,name='bran_home'),
path('view-as/<int:pk>/',parity_views.view_as,name='view_as'),
path('corrections/',parity_views.corrections_home,name='corrections'),
path('corrections/<int:pk>/',parity_views.correction_detail,name='correction_detail'),path('sales-goods/',views.sales_goods_home,name='sales_goods_home'),path('sales-goods/send/',views.sales_goods_send,name='sales_goods_send'),path('sales-goods/<int:pk>/',views.sales_goods_detail,name='sales_goods_detail'),path('finished/counts/',views.finished_counts,name='finished_counts'),path('finished/counts/<int:pk>/',views.finished_count_detail,name='finished_count_detail'),path('finished/',views.finished_home,name='finished_home'),path('finished/send/',views.finished_send,name='finished_send'),path('finished/<int:pk>/',views.finished_detail,name='finished_detail'),path('production/',views.production_home,name='production_home'), path('production/milling/',views.milling,name='milling'), path('production/packaging/',views.packaging,name='packaging'), path('',views.home,name='home'), path('cleaning/send/',views.cleaning_issue,name='cleaning_issue'), path('cleaning/receive/',views.cleaning_return,name='cleaning_return'),path('cleaning/<int:pk>/',views.cleaning_detail,name='cleaning_detail'), path('production/send/',views.production_issue,name='production_issue'),path('production/<int:pk>/review/',views.production_decide,name='production_decide')]
