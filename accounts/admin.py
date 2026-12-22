from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import User

try:
    admin.site.disable_action('delete_selected')
except Exception:
    pass

@admin.register(User)
class UserAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("full_name", "username", "role", "status", "created_at")
    list_filter = ("role", "status")
    search_fields = ("full_name", "username")
    exclude = ("password_hash",)

# Django auth admin also look-only, no exceptions.
from django.contrib.auth.models import User as AuthUser, Group
for _m in (AuthUser, Group):
    try: admin.site.unregister(_m)
    except admin.sites.NotRegistered: pass
    admin.site.register(_m, type(f'ReadOnly{_m.__name__}Admin', (ReadOnlyAdminMixin, admin.ModelAdmin), {'actions': []}))
