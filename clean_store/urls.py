from django.urls import path
from django.views.generic import RedirectView
from clean_store import views

app_name = 'clean_store'

urlpatterns = [
    path('dashboard/', views.dashboard, name='dashboard'),
    # Legacy write routes closed: receiving clean bags and issuing
    # to production are recorded in the rebuilt operations screens
    # (bag_stock lane), where over/shortfall is flagged for the MD.
    # The old lane credited clean stock with no sent-vs-received
    # check. Names kept so old links land in the right place.
    path('receive/', RedirectView.as_view(pattern_name='operations:cleaning_return', permanent=False), name='receive'),
    path('issue/', RedirectView.as_view(pattern_name='operations:production_issue', permanent=False), name='issue'),
    path('return/<int:return_id>/acknowledge/', views.acknowledge_return, name='acknowledge_return'),
    path('list/', views.list_records, name='list'),
]
