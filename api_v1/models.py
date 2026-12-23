"""API-owned tables. User references are plain ids: the repo's accounts.User is
not AUTH_USER_MODEL, so FKs to it would break in standalone/test installs.
Coordinator may convert user_id to FK('accounts.User') at integration if desired."""
import uuid
from django.db import models


class ApiRecord(models.Model):
    """Generic persistence for endpoints with no existing model yet
    (customers, cleaners, suppliers, machines, products, pack-sizes,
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
