import datetime as _dt
import re as _re
from decimal import Decimal as _Decimal, InvalidOperation as _InvalidOperation

from django.core.exceptions import ValidationError
from django.db import models
from accounts.models import User
from finished_store.models import PRODUCT_SIZE_CHOICES, CHANNEL_CHOICES
from procurement.models import MATERIAL_CHOICES


# Price rows have reached the server spelled several ways (app segment
# values, website labels, older rows): "direct"/"gm" for the company
# price, "sales_team"/"Sales Manager" for the SM price, "Maize",
# "10 kg"/"10.0". The app's locked-price display already tolerates
# those spellings, so the server lookup must too -- otherwise the form
# shows the MD price and saving then claims the MD never set one.
_CHANNEL_ALIASES = {
    "company": "company", "company_direct": "company",
    "direct": "company", "direct_sale": "company",
    "direct_sales": "company", "gm": "company",
    "general_manager": "company", "manager": "company",
    "sales_manager": "sales_manager", "sales_team": "sales_manager",
    "sm": "sales_manager", "sales": "sales_manager",
    # Owner 2026-12-27: promoters/drivers use the sales-manager price;
    # no separate promoter/driver price exists or is stored.
    "promoter": "sales_manager", "driver": "sales_manager",
    "warehouse": "warehouse", "warehouses": "warehouse",
    "team": "sales_manager", "team_member": "sales_manager",
}
_MATERIAL_ALIASES = {
    "maize": "maize", "corn": "maize", "wheat": "wheat",
}


def _squash(value):
    return _re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())


def normalize_price_channel(value):
    """Canonical price channel, or the squashed input if unknown."""
    key = _squash(value)
    return _CHANNEL_ALIASES.get(key, key)


def normalize_price_material(value):
    """Canonical material ('maize'/'wheat'), or squashed input."""
    key = _squash(value)
    for prefix, canon in (("maize", "maize"), ("corn", "maize"),
                          ("wheat", "wheat")):
        if key == prefix or key.startswith(prefix + "_"):
            return canon
    return _MATERIAL_ALIASES.get(key, key)


def normalize_price_size(value):
    """Canonical pack size label: 10, '10.0', '10 kg', '10000g' all
    become '10kg'; 1/'1.0' become '1kg'. Unknown input is returned
    squashed so it simply matches nothing."""
    if value in (None, ""):
        return "10kg"
    if isinstance(value, (int, float, _Decimal)):
        num = _Decimal(str(value))
    else:
        m = _re.match(r"^\s*(\d+(?:\.\d+)?)\s*(kg|g)?\s*$",
                      str(value).strip().lower())
        if not m:
            return _squash(value)
        try:
            num = _Decimal(m.group(1))
        except _InvalidOperation:
            return _squash(value)
        if m.group(2) == "g":
            num = num / 1000
    if num <= 0:
        return _squash(value)
    label = format(num.normalize(), "f") if num == num.to_integral_value() \
        else format(num.normalize(), "f")
    return f"{label}kg"


def _size_kg(label):
    try:
        return _Decimal(str(label).replace("kg", ""))
    except _InvalidOperation:
        return None

# CommissionConfig channel choices — who earns commission on sales under the SM
COMMISSION_CHANNEL_CHOICES = [
    ('sales_team', 'Sales Team'),
]


class PriceConfig(models.Model):
    """MD-only price configuration, versioned per channel, material type, and product size."""
    channel = models.CharField(max_length=15, choices=CHANNEL_CHOICES)
    material_type = models.CharField(
        max_length=10, choices=MATERIAL_CHOICES, default='maize',
        help_text='Maize or Wheat'
    )
    product_size = models.CharField(max_length=5, choices=PRODUCT_SIZE_CHOICES)
    price_per_unit = models.DecimalField(max_digits=12, decimal_places=2)
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_config'
        ordering = ['-effective_from', 'channel', 'material_type', 'product_size']

    def __str__(self):
        return (f"Price | {self.channel}/{self.material_type}/{self.product_size} "
                f"| ₦{self.price_per_unit} | From {self.effective_from}")

    def save(self, *args, **kwargs):
        if self.price_per_unit is None or _Decimal(str(self.price_per_unit)) <= 0:
            raise ValidationError('Enter a price greater than zero.')
        # New/edited rows are stored canonically whatever spelling the
        # client sent, so prices/ and every lookup agree.
        self.channel = normalize_price_channel(self.channel)
        self.material_type = normalize_price_material(self.material_type)
        self.product_size = normalize_price_size(self.product_size)
        super().save(*args, **kwargs)

    @classmethod
    def get_active_price(cls, channel, material_type, product_size,
                         sale_date, allow_future=False):
        # Per-request memo on GET reads (2026-12-29d): dashboards ask
        # for the same MD price dozens of times. Writes never run in
        # a request-cache scope, so a price change is never stale.
        try:
            from api_v1.request_cache import memo as _memo
            return _memo(
                ("price", str(channel), str(material_type),
                 str(product_size), str(sale_date), bool(allow_future)),
                lambda: cls._get_active_price(
                    channel, material_type, product_size, sale_date,
                    allow_future))
        except Exception:
            return cls._get_active_price(
                channel, material_type, product_size, sale_date,
                allow_future)

    @classmethod
    def _get_active_price(cls, channel, material_type, product_size,
                          sale_date, allow_future=False):
        """Price for channel/material/size on a date, or None.

        Channel, material and size are matched after normalisation on
        BOTH sides, so rows stored as 'direct'/'Maize'/'10 kg' (older
        clients, website labels) are found by a 'company'/'maize'/
        '10kg' lookup and vice versa. A price for another pack size
        scales (1kg request against a 10kg price divides by 10, as
        before; the reverse multiplies). Latest effective_from on or
        before the date wins; same-day ties prefer the exact size,
        then the most recently created row.

        allow_future (direct-sale path only): when the only price the
        MD has set starts after the sale date -- e.g. set today in the
        app with tomorrow's start date, which the app still displays
        as the locked price -- fall back to the latest such price
        instead of reporting 'MD has not set a price'. Other callers
        keep strict effective dating for historical lookups.
        """
        want_channel = normalize_price_channel(channel)
        want_material = normalize_price_material(material_type)
        want_size = normalize_price_size(product_size)
        want_kg = _size_kg(want_size)
        if isinstance(sale_date, _dt.datetime):
            on = sale_date.date()
        elif isinstance(sale_date, _dt.date):
            on = sale_date
        else:
            try:
                on = _dt.date.fromisoformat(str(sale_date)[:10])
            except (TypeError, ValueError):
                on = _dt.date.today()
        candidates = []
        # Price configs are a handful of MD-set rows; matching in
        # Python is what makes stored spelling variants findable.
        for row in cls.objects.all():
            if normalize_price_channel(row.channel) != want_channel:
                continue
            if normalize_price_material(row.material_type) != want_material:
                continue
            if row.price_per_unit is None or row.price_per_unit <= 0:
                continue
            row_size = normalize_price_size(row.product_size)
            row_kg = _size_kg(row_size)
            if not row_kg or not want_kg:
                continue
            eff = row.effective_from
            if isinstance(eff, _dt.datetime):
                eff = eff.date()
            if eff is None:
                continue
            candidates.append((eff, row_size == want_size, row.pk or 0,
                               row, row_kg))
        if not candidates:
            return None
        effective = [c for c in candidates if c[0] <= on]
        pool = effective or (candidates if allow_future else [])
        if not pool:
            return None
        _eff, _exact, _pk, row, row_kg = max(
            pool, key=lambda c: (c[0], c[1], c[2]))
        if row_kg == want_kg:
            return row.price_per_unit
        return row.price_per_unit * want_kg / row_kg


class CommissionConfig(models.Model):
    """MD-only commission configuration per sales channel, material type, and product size."""
    channel = models.CharField(
        max_length=20,
        choices=COMMISSION_CHANNEL_CHOICES,
        help_text='Commission applies to everyone in the sales team'
    )
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES, default='maize')
    product_size = models.CharField(max_length=5, choices=PRODUCT_SIZE_CHOICES)
    commission_pct = models.DecimalField(
        max_digits=5, decimal_places=2,
        help_text='Commission percentage (e.g. 10.00 = 10%)'
    )
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_commission_config'
        ordering = ['-effective_from', 'channel', 'material_type', 'product_size']

    def __str__(self):
        return (f"Commission | {self.channel}/{self.material_type}/{self.product_size} "
                f"| {self.commission_pct}% | From {self.effective_from}")

    def save(self, *args, **kwargs):
        pct = _Decimal(str(self.commission_pct)) if self.commission_pct is not None else None
        if pct is None or pct < 0 or pct > 100:
            raise ValidationError('Commission percentage must be between 0 and 100.')
        self.commission_pct = pct
        # One commission rate for the whole sales team (SM, promoters,
        # drivers): any channel spelling stores as sales_team.
        self.channel = "sales_team"
        self.material_type = normalize_price_material(self.material_type)
        self.product_size = normalize_price_size(self.product_size)
        super().save(*args, **kwargs)

    @classmethod
    def get_active_pct(cls, channel, material_type, product_size, sale_date):
        """Return the active commission % for a channel/material/size on a given date."""
        # Force looking up the 'sales_team' configuration as per user request
        query_size = '10kg' if product_size == '1kg' else product_size
        config = cls.objects.filter(
            channel='sales_team',
            material_type=material_type,
            product_size=query_size,
            effective_from__lte=sale_date
        ).order_by('-effective_from').first()
        return _Decimal(str(config.commission_pct)) if config else _Decimal('0')


class SalesTarget(models.Model):
    """MD-set monthly sales target for a Sales Manager."""
    sales_manager = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name='sales_targets',
        limit_choices_to={'role': 'sales_manager'}
    )
    TARGET_TYPE_CHOICES = [
        ('monthly', 'Monthly'),
        ('weekly', 'Weekly'),
    ]
    target_type = models.CharField(max_length=10, choices=TARGET_TYPE_CHOICES, default='monthly')
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES, default='maize')
    product_size = models.CharField(max_length=5, choices=PRODUCT_SIZE_CHOICES, default='10kg')
    month = models.PositiveSmallIntegerField(null=True, blank=True, help_text='Month number 1–12')
    week = models.PositiveSmallIntegerField(null=True, blank=True, help_text='ISO week number 1–53')
    year = models.PositiveSmallIntegerField()
    target_qty = models.PositiveIntegerField(help_text='Target number of sacks to sell')
    # Target reward (owner 2026-12-25): separate from retained commission.
    # MD sets target (packs and/or amount), reward and period; when the
    # target is hit in the period the MD is notified and decides/pays the
    # reward. Reward status is pending until the MD pays it.
    target_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text='Optional target as a sales amount instead of/in addition to packs')
    bonus_kind = models.CharField(
        max_length=12, default='none',
        choices=[('none', 'No bonus'), ('percentage', 'Percentage of gross sales'),
                 ('fixed', 'Fixed amount')])
    bonus_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text='Bonus % of gross sales revenue in the target period')
    reward_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text='Reward the MD may pay when the target is hit in the period')
    period_start = models.DateField(null=True, blank=True,
        help_text='Reward period start (defaults to the target month/week)')
    period_end = models.DateField(null=True, blank=True,
        help_text='Reward period end (defaults to the target month/week)')
    reward_status = models.CharField(
        max_length=10, default='pending',
        choices=[('pending', 'Pending'), ('paid', 'Paid')])
    target_hit_at = models.DateTimeField(null=True, blank=True)
    reward_paid_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='target_rewards_paid', limit_choices_to={'role': 'md'})
    reward_paid_at = models.DateTimeField(null=True, blank=True)
    reward_note = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name='targets_set',
        limit_choices_to={'role': 'md'}
    )
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_sales_target'
        ordering = ['-year', '-month', '-week', 'sales_manager__full_name']
        unique_together = ('sales_manager', 'material_type', 'product_size', 'target_type', 'month', 'week', 'year')

    def period_bounds(self):
        """(start, end) dates for progress/reward measurement."""
        import calendar
        import datetime as _dt
        if self.period_start and self.period_end:
            return self.period_start, self.period_end
        if self.target_type == 'weekly' and self.week:
            start = _dt.date.fromisocalendar(self.year, self.week, 1)
            return start, start + _dt.timedelta(days=6)
        month = self.month or 1
        last = calendar.monthrange(self.year, month)[1]
        return _dt.date(self.year, month, 1), _dt.date(self.year, month, last)

    @property
    def actual_qty(self):
        """Packs sold for this target, real lane only.

        ReportedSale (bag_stock/commerce lane) is the live sales
        record. The legacy SalesRecord lane is not added: the same
        sale can exist in both during migration, and adding them
        double-counted progress toward the target.
        """
        from commerce.models import ReportedSale
        from sales.models import SalesResult
        start, end = self.period_bounds()
        size = _Decimal(str(self.product_size).replace('kg', '') or '10')
        own = ReportedSale.objects.filter(
            recorded_by_id=self.sales_manager_id, material=self.material_type,
            pack_size_kg=size, date__gte=start, date__lte=end,
        ).aggregate(total=models.Sum('packs'))['total'] or 0
        # Team sales recorded by this manager are real-lane too and
        # are different packs from his own reported sales.
        team = SalesResult.objects.filter(
            recorded_by_id=self.sales_manager_id, material_type=self.material_type,
            is_corrected=False, date__gte=start, date__lte=end,
        ).aggregate(total=models.Sum('qty_sold'))['total'] or 0
        return own + team

    @property
    def performance_pct(self):
        """Percentage of target achieved."""
        if not self.target_qty:
            return 0
        return round((self.actual_qty / self.target_qty) * 100, 1)

    def __str__(self):
        return (f"Target | {self.sales_manager.full_name} | "
                f"{self.material_type}/{self.product_size} | "
                f"{self.month}/{self.year} | {self.target_qty} sacks")

class PackagingCostConfig(models.Model):
    """MD-only configuration for the global cost of packaging (sacks + nylon)."""
    cost_per_sack = models.DecimalField(max_digits=10, decimal_places=2, help_text='Cost of one empty sack + stitching/branding')
    nylon_cost_per_piece = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Cost of one nylon liner')
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_packaging_cost'
        ordering = ['-effective_from']

    def __str__(self):
        return f"Global Packaging Cost | ₦{self.cost_per_sack} | From {self.effective_from}"

    def save(self, *args, **kwargs):
        # Zero is a real MD setting (no sack/nylon cost); only a
        # negative cost is refused (2026-12-30d: setting the empty
        # sack cost alone must not fail for want of a nylon cost).
        if self.cost_per_sack is None or _Decimal(str(self.cost_per_sack)) <= 0:
            raise ValidationError('Enter a packaging cost greater than zero.')
        if self.nylon_cost_per_piece is None or _Decimal(str(self.nylon_cost_per_piece)) < 0:
            raise ValidationError('Enter a nylon cost of zero or more.')
        super().save(*args, **kwargs)

    @classmethod
    def get_active_config(cls, date):
        """Config in force on a date, or None. A future-dated config
        is never applied early and no cost is invented."""
        return cls.objects.filter(effective_from__lte=date).order_by('-effective_from').first()

class CleaningCostConfig(models.Model):
    """MD-only configuration for material-specific cleaning fees."""
    material_type = models.CharField(max_length=10, choices=MATERIAL_CHOICES, default='maize')
    cleaning_cost_per_bag = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Pre-cleaning payment per 100kg raw bag')
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_cleaning_cost'
        ordering = ['-effective_from', 'material_type']

    def __str__(self):
        return f"Cleaning Cost | {self.material_type} | ₦{self.cleaning_cost_per_bag} | From {self.effective_from}"

    def save(self, *args, **kwargs):
        if self.cleaning_cost_per_bag is None or _Decimal(str(self.cleaning_cost_per_bag)) < 0:
            raise ValidationError('Enter a cleaning cost of zero or more.')
        super().save(*args, **kwargs)

    @classmethod
    def get_active_config(cls, material_type, date):
        """Cleaning config in force on a date, or None (no fallback)."""
        return cls.objects.filter(
            material_type=material_type,
            effective_from__lte=date
        ).order_by('-effective_from').first()

class LabourCostConfig(models.Model):
    """MD-only configuration for the global labour cost per sold sack."""
    labour_cost_per_sack = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, 
        help_text='Labour cost per 100kg raw bag milled (automated)'
    )
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_labour_cost'
        ordering = ['-effective_from']

    def __str__(self):
        return f"Labour Cost | ₦{self.labour_cost_per_sack} | From {self.effective_from}"

    def save(self, *args, **kwargs):
        if self.labour_cost_per_sack is None or _Decimal(str(self.labour_cost_per_sack)) < 0:
            raise ValidationError('Enter a labour cost of zero or more.')
        super().save(*args, **kwargs)

    @classmethod
    def get_active_config(cls, date):
        """Labour config in force on a date, or None (no fallback)."""
        if not date:
            return None
        return cls.objects.filter(
            effective_from__lte=date
        ).order_by('-effective_from').first()

class StaffCostConfig(models.Model):
    """MD-only staff cost per raw bag (Sarah 2026-12-30), set
    separately alongside labour, cleaning and packaging costs."""
    staff_cost_per_bag = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Staff cost per 100kg raw bag')
    effective_from = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role': 'md'})
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'pricing_staff_cost'
        ordering = ['-effective_from']

    def __str__(self):
        return f"Staff Cost | \u20a6{self.staff_cost_per_bag} | From {self.effective_from}"

    def save(self, *args, **kwargs):
        if self.staff_cost_per_bag is None or _Decimal(str(self.staff_cost_per_bag)) < 0:
            raise ValidationError('Enter a staff cost of zero or more.')
        super().save(*args, **kwargs)

    @classmethod
    def get_active_config(cls, date):
        if not date:
            return None
        return cls.objects.filter(
            effective_from__lte=date).order_by('-effective_from').first()


class OperationalExpense(models.Model):
    """General operational expenses recorded by the MD for P&L tracking."""
    date = models.DateField()
    description = models.CharField(max_length=255, help_text='E.g., Fuel, Salaries, Maintenance')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    notes = models.TextField(blank=True)
    # Integration 2026-12-29b: category/paid-to/tender were sent by
    # the app and silently dropped; store them on the record.
    category = models.CharField(max_length=120, blank=True, default='')
    paid_to = models.CharField(max_length=200, blank=True, default='')
    tender = models.CharField(max_length=20, blank=True, default='')
    attachment_id = models.CharField(max_length=64, blank=True, default='')
    recorded_by = models.ForeignKey(User, on_delete=models.PROTECT, limit_choices_to={'role__in': ['md', 'manager']})  # legacy GM rows kept; new API records MD only
    # No approval step: the MD records expenses himself and each is
    # complete on record. 'approved' is the stored complete value;
    # 'rejected' only remains on legacy rows from the old flow.
    status = models.CharField(max_length=16, choices=[('approved','Complete'),('rejected','Rejected')], default='approved')
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='expenses_decided')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'pricing_expense'
        ordering = ['-date', '-created_at']

    def save(self, *args, **kwargs):
        if self.amount is None or _Decimal(str(self.amount)) <= 0:
            raise ValidationError('Enter an expense amount greater than zero.')
        if self.status == 'pending':
            # Legacy rows / old clients: complete on record.
            self.status = 'approved'
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = list(
                    dict.fromkeys([*kwargs['update_fields'], 'status']))
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Expense | {self.date} | {self.description} | ₦{self.amount}"
