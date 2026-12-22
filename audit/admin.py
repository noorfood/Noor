from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import AuditLog

@admin.register(AuditLog)
class AuditLogAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('timestamp','user_name','user_role','module','action','object_type')
    list_filter = ('module','action','timestamp')
    search_fields = ('user_name','description')
    def has_add_permission(self,request):return False
    def has_change_permission(self,request,obj=None):return False
    def has_delete_permission(self,request,obj=None):return False
