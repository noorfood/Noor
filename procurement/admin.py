from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import RawMaterialReceipt, RawMaterialIssuance

@admin.register(RawMaterialReceipt)
class RawMaterialReceiptAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'supplier', 'num_bags', 'received_by')
    list_filter = ('material_type', 'date')
    search_fields = ('supplier', 'reference_no')

@admin.register(RawMaterialIssuance)
class RawMaterialIssuanceAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'num_bags_issued', 'issued_to', 'issued_by')
    list_filter = ('material_type', 'date')
