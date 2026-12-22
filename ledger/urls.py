from django.urls import path
from . import views
app_name='ledger'
urlpatterns=[path('<str:code>/',views.public_receipt,name='public_receipt')]
