from django import forms
from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import User

try:
    admin.site.disable_action('delete_selected')
except Exception:
    pass


class UserRecoveryForm(forms.ModelForm):
    """Django super-admin MD recovery: reset password / restore MD role.

    Only a Django superuser sees the editable form. Everyone else gets
    the read-only admin. Setting a new password here hashes it with
    the account's own set_password and forces a change/keep prompt.
    """
    new_password = forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False),
        help_text="Super-admin recovery only: set a new temporary "
                  "password for this account.")

    class Meta:
        model = User
        fields = ("full_name", "username", "role", "store_type",
                  "status", "must_change_password", "notes")

    def save(self, commit=True):
        user = super().save(commit=False)
        raw = self.cleaned_data.get("new_password")
        if raw:
            user.set_password(raw)
            user.must_change_password = True
        if commit:
            user.save()
            # Keep permanent-role assignment in step with a recovery
            # role assignment made in the admin panel.
            try:
                from api_v1.role_management import (
                    normalize_role, _start_assignment, revoke_access)
                api_role = normalize_role(user.role, user.store_type)
                if api_role and user.status == "active":
                    _start_assignment(api_role, user, None,
                                      "Django super-admin recovery")
                revoke_access(user.pk)
            except Exception:
                pass
        return user


@admin.register(User)
class UserAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("full_name", "username", "role", "status", "created_at")
    list_filter = ("role", "status")
    search_fields = ("full_name", "username")
    exclude = ("password_hash",)
    form = UserRecoveryForm

    def has_change_permission(self, request, obj=None):
        # MD recovery path: Django super-admin only.
        return bool(request is not None and getattr(request, "user", None) and request.user.is_superuser)

    def has_add_permission(self, request):
        return bool(request is not None and getattr(request, "user", None) and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        if request is not None and getattr(request, "user", None) and request.user.is_superuser:
            return ("created_at", "created_by")
        return [f.name for f in self.model._meta.fields]


# Permanent roles / assignments / counted changes in admin.
try:
    from api_v1.models import (PermanentRole, RoleAssignment,
                               RoleChangeRequest, RoleCountLine)

    @admin.register(PermanentRole)
    class PermanentRoleAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
        list_display = ("code", "title")
        actions = []

        def has_delete_permission(self, request, obj=None):
            return False

    @admin.register(RoleAssignment)
    class RoleAssignmentAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
        list_display = ("role", "user_name", "user_id", "is_current",
                        "is_cover", "started_at", "ended_at")
        list_filter = ("role", "is_current", "is_cover")
        actions = []

        def has_change_permission(self, request, obj=None):
            return bool(request is not None and getattr(request, "user", None) and request.user.is_superuser)

        def has_add_permission(self, request):
            return bool(request is not None and getattr(request, "user", None) and request.user.is_superuser)

        def has_delete_permission(self, request, obj=None):
            return False

        def get_readonly_fields(self, request, obj=None):
            if request is not None and getattr(request, "user", None) and request.user.is_superuser:
                return ("created_at", "updated_at")
            return [f.name for f in self.model._meta.fields]

    @admin.register(RoleChangeRequest)
    class RoleChangeRequestAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
        list_display = ("id", "action", "role", "status", "created_at")
        list_filter = ("action", "role", "status")
        actions = []

    @admin.register(RoleCountLine)
    class RoleCountLineAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
        list_display = ("request", "role", "label", "material",
                        "expected_quantity", "counted_quantity",
                        "difference")
        actions = []
except Exception:
    pass

# Django auth admin also look-only, no exceptions.
from django.contrib.auth.models import User as AuthUser, Group
for _m in (AuthUser, Group):
    try: admin.site.unregister(_m)
    except admin.sites.NotRegistered: pass
    admin.site.register(_m, type(f'ReadOnly{_m.__name__}Admin', (ReadOnlyAdminMixin, admin.ModelAdmin), {'actions': []}))
