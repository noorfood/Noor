from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import SalesPerson, SalesRecord

@admin.register(SalesPerson)
class SalesPersonAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('name', 'channel', 'status', 'created_at')
    list_filter = ('channel', 'status')
    search_fields = ('name',)

@admin.register(SalesRecord)
class SalesRecordAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'sales_person', 'material_type', 'qty_sold', 'total_value', 'status')
    list_filter = ('material_type', 'status', 'date', 'channel')
    search_fields = ('buyer_name',)
