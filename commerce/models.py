import uuid
from django.db import models
from django.db.models import Q
from accounts.models import User
from procurement.models import MATERIAL_CHOICES

class ReportedSale(models.Model):
    request_key=models.UUIDField(unique=True,editable=False,default=uuid.uuid4)
    date=models.DateField()
    material=models.CharField(max_length=10,choices=MATERIAL_CHOICES)
    pack_size_kg=models.DecimalField(max_digits=8,decimal_places=2)
    packs=models.PositiveIntegerField()
    unit_price=models.DecimalField(max_digits=12,decimal_places=2)
    total=models.DecimalField(max_digits=14,decimal_places=2)
    # Retained-at-sale commission snapshot (owner 2026-12-25): seller keeps
    # commission_amount at sale; expected_company_amount is what they
    # accumulate and send to the GM. Computed server-side in save().
    commission_pct=models.DecimalField(max_digits=5,decimal_places=2,default=0)
    commission_amount=models.DecimalField(max_digits=14,decimal_places=2,default=0)
    expected_company_amount=models.DecimalField(max_digits=14,decimal_places=2,default=0)
    buyer=models.CharField(max_length=200,blank=True)
    customer_phone=models.CharField(max_length=40,blank=True)
    payment_status=models.CharField(max_length=10,blank=True,choices=[('partial','Partial'),('full','Full')])
    amount_paid=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    payment_method=models.CharField(max_length=10,blank=True)
    notes=models.CharField(max_length=1000,blank=True)
    recorded_by=models.ForeignKey(User,on_delete=models.PROTECT,related_name='reported_sales')
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=['-created_at','-id']
        constraints=[models.CheckConstraint(condition=Q(packs__gt=0),name='reported_sale_packs_positive'),models.CheckConstraint(condition=Q(pack_size_kg__gt=0),name='reported_sale_size_positive'),models.CheckConstraint(condition=Q(unit_price__gt=0),name='reported_sale_price_positive'),models.CheckConstraint(condition=Q(total__gt=0),name='reported_sale_total_positive')]
    @property
    def gross_amount(self):
        return self.total
    def save(self,*args,**kwargs):
        if self.pk:raise ValueError('Sale reports cannot be edited.')
        from decimal import Decimal
        if not self.total:
            self.total=Decimal(str(self.unit_price or 0))*int(self.packs or 0)
        self.total=Decimal(str(self.total)).quantize(Decimal('0.01'))
        from pricing.retained import split_sale
        _pct=None
        try:
            from api_v1.contract_b import commission_pct_for
            from api_v1.models import CommissionRate
            if CommissionRate.objects.filter(sales_manager_id=self.recorded_by_id).exists():
                _pct=commission_pct_for(self.recorded_by_id,self.material,self.date)
        except Exception:
            _pct=None
        pct,commission,expected=split_sale(self.total,self.material,sale_date=self.date,pack_size_kg=self.pack_size_kg,pct_override=_pct)
        self.commission_pct=pct;self.commission_amount=commission;self.expected_company_amount=expected
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Sale reports cannot be deleted.')

class ReportedCustomerPayment(models.Model):
    request_key=models.UUIDField(unique=True,editable=False,default=uuid.uuid4)
    sale=models.ForeignKey(ReportedSale,on_delete=models.PROTECT,related_name='customer_payments')
    date=models.DateField()
    method=models.CharField(max_length=12,choices=[('cash','Cash'),('transfer','Transfer')])
    amount=models.DecimalField(max_digits=14,decimal_places=2)
    note=models.CharField(max_length=500,blank=True)
    recorded_by=models.ForeignKey(User,on_delete=models.PROTECT,related_name='reported_customer_payments')
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=['created_at','id']
        constraints=[models.CheckConstraint(condition=Q(amount__gt=0),name='reported_payment_amount_positive')]
    def save(self,*args,**kwargs):
        if self.pk:raise ValueError('Payment reports cannot be edited.')
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Payment reports cannot be deleted.')

class MoneyHandover(models.Model):
    """A reported money handover; confirmation is a person's statement, not bank verification."""
    request_key=models.UUIDField(unique=True,editable=False,default=uuid.uuid4)
    date=models.DateField()
    sender=models.ForeignKey(User,on_delete=models.PROTECT,related_name='money_handover_sent')
    recipient=models.ForeignKey(User,on_delete=models.PROTECT,related_name='money_handover_assigned')
    route=models.CharField(max_length=16,choices=[('sales_to_gm','Sales manager to GM'),('gm_to_md','GM to MD')])
    method=models.CharField(max_length=12,choices=[('cash','Cash'),('transfer','Transfer')])
    amount=models.DecimalField(max_digits=14,decimal_places=2)
    reference=models.CharField(max_length=150,blank=True)
    note=models.CharField(max_length=500,blank=True)
    status=models.CharField(db_index=True, max_length=20,choices=[('pending','Pending'),('partial','Partial'),('confirmed','Confirmed'),('review','Needs review'),('returned','Returned'),('returned_confirmed','Return confirmed')],default='pending')
    return_confirmed_qty=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    return_confirmed_by=models.ForeignKey(User,on_delete=models.PROTECT,null=True,blank=True,related_name='money_handover_return_confirmed')
    return_confirmed_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    decided_at=models.DateTimeField(null=True,blank=True)
    decided_by=models.ForeignKey(User,on_delete=models.PROTECT,null=True,blank=True,related_name='money_handover_decisions')
    reason=models.CharField(max_length=500,blank=True)
    # Expected company money snapshot (owner 2026-12-25): for sales_to_gm,
    # the sender's accumulated expected_company_amount not yet sent, at
    # send time. GM confirmation is checked against it; shortfall/over
    # is flagged and the MD notified on shortfall.
    expected_amount=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    variance_amount=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    confirmation_flag=models.CharField(max_length=12,blank=True,default='',choices=[('',''),('exact','Exact'),('shortfall','Shortfall'),('over','Over')])
    attachment_id=models.CharField(max_length=64,blank=True,default='')
    # GM->MD source pool (Sarah 2026-12-29); blank = legacy/unattributed.
    source=models.CharField(max_length=24,blank=True,default='',choices=[('',''),('direct_sales','Direct sales'),('sales_manager_money','Sales manager money'),('bran_money','Bran money')])
    version=models.PositiveIntegerField(default=1)
    edit_history=models.JSONField(default=list,blank=True)
    # Reject/return dispute (Sarah 2026-12-30): stage on top of the
    # frozen disputed/review status; see api_v1.handover_ops.
    dispute_stage=models.CharField(max_length=32,blank=True,default='',db_index=True)
    dispute_qty=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    dispute_rejected_by_id=models.IntegerField(null=True,blank=True)
    dispute_rejected_by_name=models.CharField(max_length=200,blank=True)
    dispute_rejected_at=models.DateTimeField(null=True,blank=True)
    dispute_against_by_id=models.IntegerField(null=True,blank=True)
    dispute_against_by_name=models.CharField(max_length=200,blank=True)
    dispute_against_at=models.DateTimeField(null=True,blank=True)
    dispute_against_note=models.CharField(max_length=500,blank=True)
    dispute_referred_by_id=models.IntegerField(null=True,blank=True)
    dispute_referred_by_name=models.CharField(max_length=200,blank=True)
    dispute_referred_at=models.DateTimeField(null=True,blank=True)
    dispute_referral_note=models.CharField(max_length=500,blank=True)
    dispute_settle_outcome=models.CharField(max_length=24,blank=True,default='')
    dispute_settle_note=models.CharField(max_length=500,blank=True)
    dispute_settled_by_id=models.IntegerField(null=True,blank=True)
    dispute_settled_by_name=models.CharField(max_length=200,blank=True)
    dispute_settled_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        ordering=['-created_at','-id']
        constraints=[
            models.CheckConstraint(condition=Q(amount__gt=0),name='money_handover_positive'),
            models.CheckConstraint(condition=~Q(sender=models.F('recipient')),name='money_handover_distinct_people'),
            models.CheckConstraint(condition=Q(method__in=['cash','transfer']),name='money_handover_method_valid'),
            models.CheckConstraint(condition=Q(route__in=['sales_to_gm','gm_to_md']),name='money_handover_route_valid'),
            models.CheckConstraint(condition=(Q(status='pending',decided_at__isnull=True,decided_by__isnull=True)|Q(status__in=['partial','review','confirmed','returned','returned_confirmed'],decided_at__isnull=False,decided_by__isnull=False)),name='money_handover_decision_consistent'),
        ]
    def expected_outstanding_before(self):
        from decimal import Decimal
        expected=ReportedSale.objects.filter(recorded_by_id=self.sender_id).aggregate(n=models.Sum('expected_company_amount'))['n'] or Decimal('0')
        # Team sales accumulate company due to the SM too (2026-12-27).
        from django.apps import apps as _apps
        _Result=_apps.get_model('sales.SalesResult')
        expected=Decimal(str(expected))+Decimal(str(_Result.objects.filter(recorded_by_id=self.sender_id,is_corrected=False).aggregate(n=models.Sum('net_due_to_company'))['n'] or 0))
        # Owner 2026-12-26: sending only queues the handover; money stays
        # with the sender until the receiver accepts (records a receipt).
        receipts=MoneyHandoverReceipt.objects.filter(handover__sender_id=self.sender_id,handover__route='sales_to_gm').exclude(corrections__status='approved')
        if self.pk:receipts=receipts.exclude(handover_id=self.pk)
        sent_total=receipts.aggregate(n=models.Sum('amount'))['n'] or Decimal('0')
        # Money held before recording started counts as held.
        from django.apps import apps as _apps2
        try:
            _Opening=_apps2.get_model('api_v1','OpeningBalance')
            expected+=Decimal(str(_Opening.objects.filter(staff_id=self.sender_id,balance_type='money').aggregate(n=models.Sum('delta'))['n'] or 0))
        except LookupError:
            pass
        # Handovers already waiting have claimed their amount.
        queued_qs=MoneyHandover.objects.filter(sender_id=self.sender_id,route='sales_to_gm',status__in=('pending','review'))
        if self.pk:queued_qs=queued_qs.exclude(pk=self.pk)
        queued=queued_qs.aggregate(n=models.Sum('amount'))['n'] or Decimal('0')
        queued_receipts=MoneyHandoverReceipt.objects.filter(handover__in=queued_qs).exclude(corrections__status='approved').aggregate(n=models.Sum('amount'))['n'] or Decimal('0')
        return expected-sent_total-(queued-queued_receipts)
    def evaluate_confirmation(self,received_total):
        """Flag received vs expected snapshot. Returns flag or ''."""
        from decimal import Decimal
        if self.expected_amount is None:return ''
        received=Decimal(str(received_total))
        self.variance_amount=(received-self.expected_amount).quantize(Decimal('0.01'))
        self.confirmation_flag='exact' if self.variance_amount==0 else 'shortfall' if self.variance_amount<0 else 'over'
        return self.confirmation_flag
    def save(self,*args,**kwargs):
        if self.pk and (not kwargs.get('update_fields') or not set(kwargs['update_fields']) <= {'status','reason','decided_at','decided_by','expected_amount','variance_amount','confirmation_flag','return_confirmed_qty','return_confirmed_by','return_confirmed_at','version','edit_history','source','amount','dispute_stage','dispute_qty','dispute_rejected_by_id','dispute_rejected_by_name','dispute_rejected_at','dispute_against_by_id','dispute_against_by_name','dispute_against_at','dispute_against_note','dispute_referred_by_id','dispute_referred_by_name','dispute_referred_at','dispute_referral_note','dispute_settle_outcome','dispute_settle_note','dispute_settled_by_id','dispute_settled_by_name','dispute_settled_at'}):raise ValueError('Handover details cannot be edited.')
        if not self.pk and self.route=='sales_to_gm' and self.expected_amount is None:
            from decimal import Decimal
            self.expected_amount=self.expected_outstanding_before().quantize(Decimal('0.01'))
            self.variance_amount=(Decimal(str(self.amount))-self.expected_amount).quantize(Decimal('0.01'))
            self.confirmation_flag='exact' if self.variance_amount==0 else 'shortfall' if self.variance_amount<0 else 'over'
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Money handovers cannot be deleted.')

class MoneyHandoverEvent(models.Model):
    handover=models.ForeignKey(MoneyHandover,on_delete=models.PROTECT,related_name='events')
    kind=models.CharField(max_length=12,choices=[('sent','Reported'),('confirmed','Confirmed'),('review','Needs review'),('corrected','Receipt corrected')])
    actor=models.ForeignKey(User,on_delete=models.PROTECT)
    reason=models.CharField(max_length=500,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=['created_at','id']
        # Multiple decisions can occur after an approved correction.
    def save(self,*args,**kwargs):
        if self.pk:raise ValueError('Handover events cannot be edited.')
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Handover events cannot be deleted.')

class MoneyHandoverReceipt(models.Model):
    """A recipient's recorded receipt, not independent bank verification."""
    request_key=models.UUIDField(unique=True,editable=False,default=uuid.uuid4)
    handover=models.ForeignKey(MoneyHandover,on_delete=models.PROTECT,related_name='receipts')
    amount=models.DecimalField(max_digits=14,decimal_places=2)
    actor=models.ForeignKey(User,on_delete=models.PROTECT)
    note=models.CharField(max_length=500,blank=True)
    source=models.CharField(max_length=20,choices=[('entered','Entered'),('legacy_full','Previous full confirmation')],default='entered')
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=['created_at','id']
        constraints=[models.CheckConstraint(condition=Q(amount__gt=0),name='money_receipt_amount_positive'),models.CheckConstraint(condition=Q(source__in=['entered','legacy_full']),name='money_receipt_source_valid')]
    def save(self,*args,**kwargs):
        if self.pk:raise ValueError('Money receipt records cannot be edited.')
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Money receipt records cannot be deleted.')

class ReportedPaymentAllocation(models.Model):
    """Sender's attribution of a reported customer payment to a reported handover.

    It is neither verification of the payment nor proof of receipt by the company.
    """
    request_key=models.UUIDField(unique=True,editable=False,default=uuid.uuid4)
    payment=models.ForeignKey(ReportedCustomerPayment,on_delete=models.PROTECT,related_name='handover_allocations')
    handover=models.ForeignKey(MoneyHandover,on_delete=models.PROTECT,related_name='payment_allocations')
    amount=models.DecimalField(max_digits=14,decimal_places=2)
    recorded_by=models.ForeignKey(User,on_delete=models.PROTECT)
    note=models.CharField(max_length=500,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=['created_at','id']
        constraints=[models.CheckConstraint(condition=Q(amount__gt=0),name='reported_allocation_positive')]
    def save(self,*args,**kwargs):
        if self.pk:raise ValueError('Reported allocations cannot be edited.')
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Reported allocations cannot be deleted.')


class MoneyCorrectionRequest(models.Model):
    """An approved request voids one source entry, retaining its history."""
    request_key=models.UUIDField(unique=True,editable=False,default=uuid.uuid4)
    handover=models.ForeignKey(MoneyHandover,on_delete=models.PROTECT,related_name='corrections')
    receipt=models.ForeignKey(MoneyHandoverReceipt,on_delete=models.PROTECT,null=True,blank=True,related_name='corrections')
    allocation=models.ForeignKey(ReportedPaymentAllocation,on_delete=models.PROTECT,null=True,blank=True,related_name='corrections')
    reason=models.CharField(max_length=500)
    requested_by=models.ForeignKey(User,on_delete=models.PROTECT,related_name='money_corrections_requested')
    created_at=models.DateTimeField(auto_now_add=True)
    status=models.CharField(max_length=10,choices=[('pending','Waiting'),('approved','Approved'),('rejected','Rejected')],default='pending')
    decision_note=models.CharField(max_length=500,blank=True)
    decided_by=models.ForeignKey(User,on_delete=models.PROTECT,null=True,blank=True,related_name='money_corrections_decided')
    decided_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        ordering=['-created_at','-id']
        constraints=[
            models.CheckConstraint(condition=(Q(receipt__isnull=False,allocation__isnull=True)|Q(receipt__isnull=True,allocation__isnull=False)),name='money_correction_one_target'),
            models.CheckConstraint(condition=(Q(status='pending',decided_at__isnull=True,decided_by__isnull=True)|Q(status__in=['approved','rejected'],decided_at__isnull=False,decided_by__isnull=False)),name='money_correction_decision_valid'),
            models.UniqueConstraint(fields=['receipt'],condition=Q(status='pending',receipt__isnull=False),name='one_pending_receipt_correction'),
            models.UniqueConstraint(fields=['allocation'],condition=Q(status='pending',allocation__isnull=False),name='one_pending_allocation_correction'),
            models.UniqueConstraint(fields=['receipt'],condition=Q(status='approved',receipt__isnull=False),name='one_approved_receipt_correction'),
            models.UniqueConstraint(fields=['allocation'],condition=Q(status='approved',allocation__isnull=False),name='one_approved_allocation_correction'),
        ]
    def save(self,*args,**kwargs):
        if self.pk and set(kwargs.get('update_fields') or ()) != {'status','decision_note','decided_by','decided_at'}:raise ValueError('Correction requests cannot be edited.')
        return super().save(*args,**kwargs)
    def delete(self,*args,**kwargs):raise ValueError('Correction requests cannot be deleted.')
