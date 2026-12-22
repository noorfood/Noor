from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import MasterRecord, BankAccount, ControlConfig, Attachment, Notification
for m in (MasterRecord,BankAccount,ControlConfig,Attachment,Notification):
    admin.site.register(m,type(f'{m.__name__}Admin',(ReadOnlyAdminMixin,admin.ModelAdmin),{'actions':[]}))
