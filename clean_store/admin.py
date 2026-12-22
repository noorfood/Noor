from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import CleanRawIssuance, CleanRawReturn

@admin.register(CleanRawIssuance)
class CleanRawIssuanceAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'num_bags', 'issued_to', 'status')
    list_filter = ('material_type', 'status', 'date')

@admin.register(CleanRawReturn)
class CleanRawReturnAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'date', 'material_type', 'num_bags', 'returned_by', 'status')
    list_filter = ('material_type', 'status', 'date')
