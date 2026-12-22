from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import FinishedGoodsReceipt, FinishedGoodsIssuance, FinishedGoodsReturn

@admin.register(FinishedGoodsReceipt)
class FinishedGoodsReceiptAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'qty_received', 'status', 'submitted_by')
    list_filter = ('material_type', 'status', 'date')

@admin.register(FinishedGoodsIssuance)
class FinishedGoodsIssuanceAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'qty_issued', 'channel', 'status')
    list_filter = ('material_type', 'channel', 'status', 'date')

@admin.register(FinishedGoodsReturn)
class FinishedGoodsReturnAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'qty_returned', 'returned_by')
    list_filter = ('material_type', 'date')
