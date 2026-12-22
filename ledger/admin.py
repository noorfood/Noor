from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import CustodyEntry,ReceiptCode,SigningChallenge
for m in (CustodyEntry,ReceiptCode,SigningChallenge):
    admin.site.register(m,type(f'{m.__name__}Admin',(ReadOnlyAdminMixin,admin.ModelAdmin),{'actions':[]}))
