"""API-owned tables. User references are plain ids: the repo's accounts.User is
not AUTH_USER_MODEL, so FKs to it would break in standalone/test installs.
Coordinator may convert user_id to FK('accounts.User') at integration if desired."""
import uuid
from django.db import models


class ApiRecord(models.Model):
    """Generic persistence for endpoints with no existing model yet
    (customers, cleaners, suppliers, products, pack-sizes,
    credit-limits, stock-adjustments, settings, daily no-activity, sync items).
    Payload is the validated JSON body; promote hot kinds to real models later
    without changing the API shape."""
    kind = models.CharField(max_length=80, db_index=True)
    reference = models.CharField(max_length=80, blank=True, db_index=True)
    status = models.CharField(max_length=40, default="recorded", db_index=True)
    parent_id = models.CharField(max_length=80, blank=True)
    payload = models.JSONField(default=dict)
    owner_id = models.IntegerField(null=True, blank=True, db_index=True)
    owner_role = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta: ordering = ["-id"]


class Device(models.Model):
    user_id = models.IntegerField(db_index=True)
    device_id = models.CharField(max_length=200)
    push_token = models.CharField(max_length=500, blank=True)
    biometric_enabled = models.BooleanField(default=False)
    platform = models.CharField(max_length=40, blank=True)
    public_key = models.TextField(blank=True, help_text="Device-bound signing key (Phase 0 answer 4.5); challenge verification is an integration TODO.")
    # False after logout/unregister or when the push token rotated to another
    # user on a shared phone; push only ever targets active devices.
    is_active = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta: unique_together = [("user_id", "device_id")]


class RefreshTokenRecord(models.Model):
    jti_hash = models.CharField(max_length=64, unique=True)
    user_id = models.IntegerField(db_index=True)
    device_id = models.CharField(max_length=200, blank=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    replaced_by = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class IdempotencyRecord(models.Model):
    user_id = models.IntegerField(null=True, blank=True, db_index=True)
    key = models.CharField(max_length=200)
    method = models.CharField(max_length=10)
    path = models.CharField(max_length=300)
    body_hash = models.CharField(max_length=64)
    status_code = models.IntegerField()
    response = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta: unique_together = [("user_id", "key", "method", "path")]


class Attachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    file = models.FileField(upload_to="api_attachments/%Y/%m/", null=True, blank=True)
    filename = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=120, blank=True)
    size_bytes = models.IntegerField(default=0)
    owner_id = models.IntegerField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Notification(models.Model):
    user_id = models.IntegerField(db_index=True)
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True)
    kind = models.CharField(max_length=60, blank=True)
    reference = models.CharField(max_length=80, blank=True)
    is_read = models.BooleanField(default=False)
    # Notification-core fields (api_v1.notifications). event_key is the
    # per-user dedupe key "<event>:<reference>:<dedupe_suffix>"; blank means
    # "no dedupe" (legacy send_push rows) and is exempt from the constraint.
    event_key = models.CharField(max_length=200, blank=True, default="",
                                 db_index=True)
    category = models.CharField(max_length=60, blank=True, default="")
    deep_link = models.CharField(max_length=300, blank=True, default="")
    screen = models.CharField(max_length=120, blank=True, default="")
    payload = models.JSONField(default=dict)
    # pending|sent|not_configured|no_device|failed (see notifications.py).
    push_status = models.CharField(max_length=30, default="pending")
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["user_id", "is_read"],
                         name="notif_user_unread_idx"),
            models.Index(fields=["user_id", "kind"],
                         name="notif_user_kind_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user_id", "event_key"],
                condition=~models.Q(event_key=""),
                name="uniq_notification_user_event_key"),
        ]


class NotificationPreference(models.Model):
    """Per-user opt-out by notification category. Critical events (confirm /
    review / security / config, see api_v1.notifications.MATRIX) ignore a
    disabled preference; everything else is skipped when enabled=False.
    No row means enabled (the default)."""
    user_id = models.IntegerField(db_index=True)
    category = models.CharField(max_length=60)
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user_id", "category"],
                name="uniq_notification_pref_user_category"),
        ]


class ExportJob(models.Model):
    requested_by = models.IntegerField(null=True, blank=True)
    report = models.CharField(max_length=80, default="weekly")
    fmt = models.CharField(max_length=20, default="csv")
    status = models.CharField(max_length=30, default="queued")
    params = models.JSONField(default=dict)
    csv_text = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)


class PasswordResetRequest(models.Model):
    username = models.CharField(max_length=150)
    status = models.CharField(max_length=30, default="waiting_for_md")
    created_at = models.DateTimeField(auto_now_add=True)


class CommissionStatementRecord(models.Model):
    """Persisted commission statement (v2 G8): computed once, MD approves,
    GM records payment. Amounts are the statement snapshot; never edited."""
    sales_manager_id = models.IntegerField(db_index=True)
    period_start = models.DateField()
    period_end = models.DateField()
    statement = models.JSONField(default=dict)
    amount_payable = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    status = models.CharField(max_length=16, default="pending",
        choices=[("pending", "Waiting MD approval"), ("approved", "Approved"),
                 ("paid", "Paid"), ("rejected", "Rejected")])
    created_by_id = models.IntegerField(null=True, blank=True)
    approved_by_id = models.IntegerField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    paid_by_id = models.IntegerField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    payment_method = models.CharField(max_length=20, blank=True)
    payment_reference = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ["-id"]


class BranCollection(models.Model):
    """Store officer records a bran collection; GM confirms with amount paid.

    Owner flow 2026-12-24: GM collects the customer's money and sends the
    customer to the store; the store officer records what the customer
    collects (name, phone, bags); GM confirmation enters amount paid
    (partial/full) and only then is a bran sale (production.BrandSale)
    saved, which is what deducts the bran balance.
    """
    material = models.CharField(max_length=10)  # wheat | maize
    customer_name = models.CharField(max_length=200)
    customer_phone = models.CharField(max_length=40, blank=True)
    bags = models.PositiveIntegerField()
    status = models.CharField(max_length=24, default="pending_gm", db_index=True,
        choices=[("pending_gm", "Waiting GM confirmation"),
                 ("partial", "Part confirmed"),
                 ("confirmed", "Confirmed"),
                 ("rejected", "Rejected"),
                 ("shortage_waiting_md", "Shortage: waiting for MD"),
                 ("closed_with_shortage", "Closed with shortage")])
    confirmed_bags = models.PositiveIntegerField(default=0)
    shortage_qty = models.PositiveIntegerField(default=0)
    shortage_reason = models.CharField(max_length=500, blank=True)
    shortage_by_id = models.IntegerField(null=True, blank=True)
    shortage_by_name = models.CharField(max_length=200, blank=True)
    shortage_at = models.DateTimeField(null=True, blank=True)
    shortage_md_decision = models.CharField(max_length=20,blank=True,default='')
    shortage_md_decided_by_id = models.IntegerField(null=True,blank=True)
    shortage_md_decided_by_name = models.CharField(max_length=200,blank=True)
    shortage_md_decided_at = models.DateTimeField(null=True,blank=True)
    shortage_md_decision_note = models.CharField(max_length=500,blank=True)
    version = models.PositiveIntegerField(default=1)
    edit_history = models.JSONField(default=list, blank=True)
    recorded_by_id = models.IntegerField(db_index=True)
    confirmed_by_id = models.IntegerField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2,
                                      null=True, blank=True)
    # Integration 2026-12-29b: GM-entered total price for the bags
    # (no bran price config exists; never invented server-side).
    unit_price = models.DecimalField(max_digits=14, decimal_places=2,
                                     null=True, blank=True)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                       null=True, blank=True)
    payment_status = models.CharField(max_length=10, blank=True,
        choices=[("partial", "Partial"), ("full", "Full")])
    payment_method = models.CharField(max_length=10, blank=True)
    bran_sale_id = models.IntegerField(null=True, blank=True)
    over_balance = models.BooleanField(default=False)
    rejection_reason = models.CharField(max_length=500, blank=True)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ["-id"]


class RecordCorrection(models.Model):
    """Staff correction request: MD approves, then the edit is applied.

    Old and new values are both kept so the record shows as edited with
    the original and the correction side by side.
    """
    requested_by_id = models.IntegerField(db_index=True)
    resource = models.CharField(max_length=80, db_index=True)
    record_id = models.IntegerField(db_index=True)
    requested_change = models.TextField()
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=16, default="pending",
        choices=[("pending", "Waiting MD decision"),
                 ("approved", "Approved"),
                 ("rejected", "Rejected"),
                 ("applied", "Applied")])
    old_values = models.JSONField(default=dict)
    new_values = models.JSONField(default=dict)
    # Sarah 2026-12-29: structured correct figure the MD approves,
    # discussed-with-receiver tick, other party + receiver stance.
    proposed_fields = models.JSONField(default=dict, blank=True)
    discussed_with_receiver = models.BooleanField(default=False)
    other_party_id = models.IntegerField(null=True, blank=True)
    receiver_stance = models.CharField(max_length=20, blank=True)
    receiver_reason = models.TextField(blank=True)
    receiver_decided_at = models.DateTimeField(null=True, blank=True)
    decided_by_id = models.IntegerField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=500, blank=True)
    applied_by_id = models.IntegerField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ["-id"]


class OpeningBalance(models.Model):
    """MD-entered opening custody baseline (Stage 2, owner 2026-12-26).

    Sets a staff member's balance for one material/type so legitimate
    stock can move under the block-over-balance rule. Signed by the MD
    and audited. For derived balances (bran, money) `delta` is added by
    the balance calculators; table-backed stocks are set directly.
    """
    staff_id = models.IntegerField(db_index=True)
    balance_type = models.CharField(max_length=40, db_index=True)
    material = models.CharField(max_length=10, blank=True)
    pack_size_kg = models.DecimalField(max_digits=8, decimal_places=2,
                                       default=10)
    quantity = models.DecimalField(max_digits=14, decimal_places=2)
    delta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    entered_by_id = models.IntegerField(db_index=True)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ["-id"]


PERMANENT_ROLES = [
    ("raw_store", "Procurement Officer"),
    ("production", "Production Officer"),
    ("finished_store", "Finished Goods Store Officer"),
    ("sales_manager", "Sales Manager"),
    ("gm", "General Manager (GM)"),
    ("md", "Managing Director (MD)"),
]


class PermanentRole(models.Model):
    """The six factory roles. They are permanent and cannot be deleted."""
    code = models.CharField(max_length=40, unique=True, choices=PERMANENT_ROLES)
    title = models.CharField(max_length=120)
    created_at = models.DateTimeField(auto_now_add=True)

    def delete(self, *args, **kwargs):
        raise models.ProtectedError(
            "Permanent roles cannot be deleted.", [self])

    class Meta:
        ordering = ["id"]


class RoleChangeRequest(models.Model):
    """MD-requested role change gated by a GM/MD stock-and-cash count."""
    ACTIONS = [
        ("assign", "Assign role"), ("change", "Change role"),
        ("swap", "Swap roles"), ("remove_role", "Remove from role"),
        ("remove_staff", "Remove staff completely"),
        ("resolve_conflict", "Resolve duplicate holders"),
    ]
    STATUSES = [
        ("pending_count", "Waiting for count"),
        ("pending_md_review", "Waiting for MD review"),
        ("recount_requested", "Recount requested"),
        ("approved", "Approved"), ("applied", "Applied"),
        ("rejected", "Rejected"), ("cancelled", "Cancelled"),
    ]
    action = models.CharField(max_length=30, choices=ACTIONS)
    role = models.CharField(max_length=40, choices=PERMANENT_ROLES)
    second_role = models.CharField(max_length=40, blank=True,
                                   choices=PERMANENT_ROLES)
    outgoing_user_id = models.IntegerField(null=True, blank=True, db_index=True)
    incoming_user_id = models.IntegerField(null=True, blank=True, db_index=True)
    second_outgoing_user_id = models.IntegerField(null=True, blank=True)
    # For change: the staff member moving is outgoing_user_id and the
    # destination is second_role. For swap, incoming is second holder.
    status = models.CharField(max_length=30, choices=STATUSES,
                              default="pending_count", db_index=True)
    requested_by_id = models.IntegerField(db_index=True)
    count_by_id = models.IntegerField(null=True, blank=True)
    counted_at = models.DateTimeField(null=True, blank=True)
    decided_by_id = models.IntegerField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)
    decision_note = models.TextField(blank=True)
    expected_balances = models.JSONField(default=list)
    differences = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]


class RoleCountLine(models.Model):
    request = models.ForeignKey(RoleChangeRequest, on_delete=models.CASCADE,
                                related_name="count_lines")
    role = models.CharField(max_length=40, choices=PERMANENT_ROLES)
    outgoing_user_id = models.IntegerField(null=True, blank=True, db_index=True)
    balance_key = models.CharField(max_length=80)
    balance_type = models.CharField(max_length=40, blank=True)
    label = models.CharField(max_length=120, blank=True)
    material = models.CharField(max_length=10, blank=True)
    unit = models.CharField(max_length=20, blank=True)
    pack_size_kg = models.DecimalField(max_digits=8, decimal_places=2,
                                       default=10)
    expected_quantity = models.DecimalField(max_digits=14, decimal_places=2,
                                            default=0)
    counted_quantity = models.DecimalField(max_digits=14, decimal_places=2,
                                           null=True, blank=True)
    difference = models.DecimalField(max_digits=14, decimal_places=2,
                                     null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]


class RoleAssignment(models.Model):
    """Role history: one row per holding (permanent or temporary cover)."""
    role = models.CharField(max_length=40, choices=PERMANENT_ROLES,
                            db_index=True)
    user_id = models.IntegerField(db_index=True)
    user_name = models.CharField(max_length=200, blank=True)
    is_current = models.BooleanField(default=True, db_index=True)
    is_cover = models.BooleanField(default=False, db_index=True)
    covers_user_id = models.IntegerField(null=True, blank=True)
    # Cover snapshot: cover person's own pre-cover personal balances +
    # pending-work ids moved from the holder, so ending cover returns
    # only the covered role's balances/work and preserves their own
    # permanent-role balances/work (owner 2026-12-27).
    cover_snapshot = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    changed_by_id = models.IntegerField(null=True, blank=True)
    changed_by_name = models.CharField(max_length=200, blank=True)
    request = models.ForeignKey(RoleChangeRequest, null=True, blank=True,
                                on_delete=models.SET_NULL,
                                related_name="assignments")
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-started_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["role"], condition=models.Q(
                    is_current=True, is_cover=False),
                name="uniq_current_permanent_role_holder"),
            models.UniqueConstraint(
                fields=["role"], condition=models.Q(
                    is_current=True, is_cover=True),
                name="uniq_current_role_cover"),
            models.UniqueConstraint(
                fields=["user_id"], condition=models.Q(
                    is_current=True, is_cover=False),
                name="uniq_current_role_per_staff"),
        ]
