from django.contrib import admin
from noor_foods.readonly_admin import ReadOnlyAdminMixin
from .models import MasterRecord, BankAccount, ControlConfig, Attachment, Notification
# Sarah final 2026-12-30: Limits keeps only late-after days + default
# credit limit (stored via the API). The legacy columns below are
# inert (kept only to avoid a destructive migration) and are hidden
# here so they cannot be mistaken for live settings: a customer's
# own limit, cash-proof threshold, and the old default/aged config.
_EXCLUDE = {
    MasterRecord: ("credit_limit",),
    ControlConfig: ("cash_proof_threshold", "default_credit_limit",
                    "aged_hours"),
}
for m in (MasterRecord, BankAccount, ControlConfig, Attachment, Notification):
    admin.site.register(m, type(f'{m.__name__}Admin',
        (ReadOnlyAdminMixin, admin.ModelAdmin),
        {'actions': [], 'exclude': _EXCLUDE.get(m, ())}))
