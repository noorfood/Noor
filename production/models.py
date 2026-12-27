from django.db import models
from accounts.models import User
from procurement.models import MATERIAL_CHOICES
from clean_store.models import CleanRawIssuance

FLAG_CHOICES = [
    ('normal', 'Normal'),
    ('warning', 'Warning'),
    ('critical', 'Critical'),
]

SHIFT_CHOICES = [
    ('morning', 'Morning'),
    ('afternoon', 'Afternoon'),
    ('night', 'Night'),
]

STATUS_CHOICES = [
    ('open', 'Open'),
    ('complete', 'Complete'),
    ('flagged', 'Flagged'),
]


class ProductionThreshold(models.Model):
    """Legacy threshold rows, kept for history only.

    Dead config (owner 2026-12-26): milling tiers are the fixed
    820/815-per-830 rule in bag_stock.tiers and packaging has no
    tier. No new threshold rows can be created and nothing reads
    these values to flag a batch."""
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES)
    standard_weight_per_bag_kg = models.PositiveIntegerField(default=100)
    expected_loss_pct = models.DecimalField(max_digits=5, decimal_places=2, default=9.00)
    normal_max_loss_pct = models.DecimalField(max_digits=5, decimal_places=2, default=9.00)
    warning_max_loss_pct = models.DecimalField(max_digits=5, decimal_places=2, default=19.00)
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'production_threshold'
        ordering = ['-effective_from']

    def save(self, *args, **kwargs):
        if not self.pk:
            from django.core.exceptions import ValidationError
            raise ValidationError('Production thresholds are no longer used. Milling tiers are fixed; packaging has no tier.')
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Threshold | {self.material_type.upper()} | Normal≤{self.normal_max_loss_pct}% | Warn≤{self.warning_max_loss_pct}% | From {self.effective_from}"


class MillingBatch(models.Model):
    """Milling phase: bags in, bulk powder out."""
    date = models.DateField()
    shift = models.CharField(max_length=10, choices=SHIFT_CHOICES)
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES)
    machine = models.CharField(max_length=100, blank=True)
    production_officer = models.ForeignKey(User, on_delete=models.PROTECT,
                                           related_name='milling_batches',
                                           limit_choices_to={'role': 'production_officer'})
    bags_milled_new = models.PositiveIntegerField(default=0, help_text='New bags milled today (from Available Balance)')
    outstanding_bags_milled = models.PositiveIntegerField(default=0, help_text='Old bags milled today (from Outstanding)')
    # Bulk powder output
    bulk_powder_kg = models.DecimalField(max_digits=12, decimal_places=2, help_text='Actual weight of powder produced')

    # Calculated fields (set on save)
    total_raw_kg = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loss_kg = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loss_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)

    # Labour Cost Tracking
    labour_unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_labour_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # Flag (set on save, not visible to production officer)
    flag_level = models.CharField(max_length=10, choices=FLAG_CHOICES, default='normal')
    flag_reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='open')

    # MD correction
    is_locked = models.BooleanField(default=True)
    unlocked_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='unlocked_milling_batches')
    correction_note = models.TextField(blank=True)

    submitted_at = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'production_milling_batch'
        ordering = ['-date', '-created_at']

    def __str__(self):
        return f"Milling #{self.pk} | {self.material_type.upper()} | {self.bulk_powder_kg} kg | {self.date}"

    def calculate_outputs(self):
        # Total bags = new bags recorded (outstanding field removed from UI)
        total_milled = self.bags_milled_new + self.outstanding_bags_milled
        total_raw = total_milled * 100
        loss = float(total_raw) - float(self.bulk_powder_kg)
        loss_p = (loss / total_raw * 100) if total_raw > 0 else 0
        return total_raw, loss, loss_p

    def determine_flag(self, loss_pct=None, threshold=None):
        """Milling tier from the single source (bag_stock.tiers):
        expected 83 kg/bag, >=820/830 ok, >815/830 warning, else
        critical. The old MD threshold rows are not read."""
        from bag_stock.tiers import milling_flag
        total_bags = self.bags_milled_new + self.outstanding_bags_milled
        level = milling_flag(self.bulk_powder_kg, total_bags)
        if level == 'ok':
            return 'normal', ''
        if level == 'warning':
            return 'warning', 'Flour is below the expected amount. GM review required.'
        return 'critical', 'Flour is well below the expected amount. MD review required.'

    def save(self, *args, **kwargs):
        total_raw, loss, loss_p = self.calculate_outputs()
        self.total_raw_kg = total_raw
        self.loss_kg = loss
        self.loss_pct = round(float(loss_p), 2)

        flag, reason = self.determine_flag(float(self.loss_pct))
        self.flag_level = flag
        self.flag_reason = reason

        if flag in ('warning', 'critical'):
            self.status = 'flagged'
        else:
            self.status = 'complete'

        # Auto-populate and calculate labour cost
        from pricing.models import LabourCostConfig
        config = LabourCostConfig.get_active_config(self.date)
        if config:
            self.labour_unit_cost = config.labour_cost_per_sack
            total_bags = self.bags_milled_new + self.outstanding_bags_milled
            self.total_labour_cost = float(self.labour_unit_cost) * float(total_bags)

        super().save(*args, **kwargs)


class PackagingBatch(models.Model):
    """Packaging phase: bulk powder in, 10kg sacks out."""
    date = models.DateField()
    shift = models.CharField(max_length=10, choices=SHIFT_CHOICES)
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES)
    production_officer = models.ForeignKey(User, on_delete=models.PROTECT,
                                           related_name='packaging_batches',
                                           limit_choices_to={'role': 'production_officer'})
    milling_batch = models.ForeignKey(MillingBatch, on_delete=models.PROTECT, related_name='packaging_batches',
                                      help_text='Milling batch this powder is drawn from')
    powder_used_kg = models.DecimalField(max_digits=12, decimal_places=2, help_text='Kg of powder used')
    qty_10kg = models.PositiveIntegerField(default=0, help_text='Number of 10kg sacks packaged')

    # Packaging Costs (auto-calculated)
    packaging_unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_packaging_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # Calculated loss for packaging (if powder spills during sacking)
    total_output_kg = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loss_kg = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loss_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)

    # Flag for consistency
    flag_level = models.CharField(max_length=10, choices=FLAG_CHOICES, default='normal')
    flag_reason = models.TextField(blank=True)

    is_locked = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def get_qty_issued(self):
        """Sum of all sacks already issued to store for this batch (pending or accepted)."""
        from django.db.models import Sum
        return self.fg_receipts.filter(status__in=['pending', 'accepted']).aggregate(t=models.Sum('qty_received'))['t'] or 0

    @property
    def get_qty_remaining(self):
        """Sacks still in the production officer's hand."""
        return max(0, self.qty_10kg - self.get_qty_issued)

    @property
    def is_fully_issued(self):
        return self.get_qty_remaining == 0

    class Meta:
        db_table = 'production_packaging_batch'
        ordering = ['-date', '-created_at']

    def __str__(self):
        return f"Packaging #{self.pk} | {self.qty_10kg} sacks | {self.date}"

    def save(self, *args, **kwargs):
        # Flour used is calculated and locked: packs x pack size
        # (legacy batches are 10kg sacks). There is no excess and
        # no packaging tier: the flag is always normal.
        self.powder_used_kg = float(self.qty_10kg) * 10
        self.total_output_kg = float(self.qty_10kg) * 10
        self.loss_kg = 0
        self.loss_pct = 0
        self.flag_level, self.flag_reason = 'normal', ''

        # Calculate Packaging Costs
        from pricing.models import PackagingCostConfig
        p_config = PackagingCostConfig.get_active_config(self.date)
        if p_config:
            u_cost = float(p_config.cost_per_sack) + float(p_config.nylon_cost_per_piece)
            self.packaging_unit_cost = u_cost
            self.total_packaging_cost = u_cost * float(self.qty_10kg)

        super().save(*args, **kwargs)


class BrandSale(models.Model):
    """Waste/pill-back seeds (bran) sold per sack by the raw store officer.
    The MD moved bran-sale recording from the GM to the raw store officer
    (2026-11-06). Bran on hand is tracked by BranReceipt below: bran
    received from milling minus bran sold here."""
    PAYMENT_CHOICES = [
        ('cash', 'Cash'),
        ('transfer', 'Transfer'),
        ('mixed', 'Cash + Transfer'),
    ]
    date = models.DateField()
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES)
    qty_sacks = models.PositiveIntegerField(help_text='Number of bran sacks sold')
    buyer_name = models.CharField(max_length=200)
    price_per_sack = models.DecimalField(max_digits=12, decimal_places=2)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    payment_method = models.CharField(max_length=10, choices=PAYMENT_CHOICES)
    amount_cash = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    amount_transfer = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    recorded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='brand_sales',
                                    limit_choices_to={'role__in': ['manager', 'store_officer']})
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_locked = models.BooleanField(default=True)

    class Meta:
        db_table = 'production_brand_sale'
        ordering = ['-date', '-created_at']

    def save(self, *args, **kwargs):
        self.total_amount = float(self.price_per_sack) * self.qty_sacks
        super().save(*args, **kwargs)

    def __str__(self):
        return (f"Bran Sale #{self.pk} | {self.material_type} × {self.qty_sacks} sacks"
                f" | ₦{self.total_amount} | {self.date}")


class BranReceipt(models.Model):
    """Bran sacks received by the raw store officer from milling.
    Bran produced was never recorded before, so the on-hand bran
    balance is receipts minus sales — nothing is derived or invented.
    Bran sales recorded before receipts existed show as a negative
    opening balance until the first receipt is recorded."""
    date = models.DateField()
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES)
    qty_sacks = models.PositiveIntegerField(help_text='Number of bran sacks received')
    received_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='bran_receipts',
                                    limit_choices_to={'role': 'store_officer'})
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_locked = models.BooleanField(default=True)

    class Meta:
        db_table = 'production_bran_receipt'
        ordering = ['-date', '-created_at']

    def __str__(self):
        return (f"Bran Receipt #{self.pk} | {self.material_type} × {self.qty_sacks} sacks"
                f" | {self.date}")
