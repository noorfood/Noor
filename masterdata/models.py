import re
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import models
def norm_phone(p): return re.sub(r'\D','',p or '')
class MasterRecord(models.Model):
    # 'machine' and 'warehouse' kinds are retired (owner 2026-12-26/27:
    # milling has no machine field; warehouse is typed on the delivery
    # form). Old rows of those kinds stay readable in history but no
    # new ones can be added.
    KINDS=[(k,k.title()) for k in ['supplier','cleaner','customer','transporter','receiver']]
    RETIRED_KINDS={'machine','warehouse'}
    # Adding a name is the owning role's work (owner 2026-12-26):
    # suppliers/cleaners raw store, customers raw store/sales manager,
    # transporter/receiver (warehouse delivery) finished store;
    # GM and MD may add any of these. Products/pack sizes are MD-only
    # and are not masterdata kinds.
    OWNING_ROLES={
        'supplier':{'store_officer:raw','manager','md'},
        'cleaner':{'store_officer:raw','manager','md'},
        'customer':{'store_officer:raw','sales_manager','manager','md'},
        'transporter':{'store_officer:finished','manager','md'},
        'receiver':{'store_officer:finished','manager','md'},
    }
    kind=models.CharField(max_length=20,choices=KINDS,db_index=True)
    name=models.CharField(max_length=200); phone=models.CharField(max_length=40,blank=True)
    phone_normalised=models.CharField(max_length=40,blank=True,db_index=True)
    state=models.CharField(max_length=100,blank=True); address=models.TextField(blank=True)
    status=models.CharField(max_length=20,default='active',choices=[('active','Active'),('closed','Closed')])
    legacy_text=models.CharField(max_length=300,blank=True)
    merged_into=models.ForeignKey('self',null=True,blank=True,on_delete=models.SET_NULL,related_name='merged_from')
    credit_limit=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        db_table='masterdata_record'
        constraints=[models.UniqueConstraint(fields=['kind','phone_normalised'],condition=models.Q(status='active')&~models.Q(phone_normalised=''),name='uniq_active_kind_phone')]
    @classmethod
    def actor_key(cls, actor):
        if actor is None:
            return ''
        if getattr(actor,'role','')=='store_officer':
            return f"store_officer:{getattr(actor,'store_type','') or ''}"
        return getattr(actor,'role','') or ''
    @classmethod
    def can_add(cls, kind, actor):
        return cls.actor_key(actor) in cls.OWNING_ROLES.get(kind,set())
    def clean(self):
        if self.kind in self.RETIRED_KINDS:
            raise ValidationError(f'{self.kind.title()} names are no longer added here.')
        if self.kind not in dict(self.KINDS):
            raise ValidationError('Choose a valid type of name to add.')
        if not (self.name or '').strip():
            raise ValidationError('Enter the name.')
        if self.phone and len(norm_phone(self.phone))<7:
            raise ValidationError('Enter a valid phone number, or leave it blank.')
        if self.credit_limit is not None and Decimal(str(self.credit_limit))<0:
            raise ValidationError('Credit limit cannot be negative.')
    def save(self,*a,**k):
        self.name=(self.name or '').strip()
        self.phone=(self.phone or '').strip()
        self.clean()
        self.phone_normalised=norm_phone(self.phone); super().save(*a,**k)
    def __str__(self): return f"{self.kind}: {self.name}"
class BankAccount(models.Model):
    name=models.CharField(max_length=200); bank_name=models.CharField(max_length=200,blank=True)
    account_ref=models.CharField(max_length=100,blank=True); status=models.CharField(max_length=20,default='active')
    class Meta: db_table='masterdata_bank_account'
class ControlConfig(models.Model):
    cash_proof_threshold=models.DecimalField(max_digits=14,decimal_places=2,default=100000)
    expense_approval_limit=models.DecimalField(max_digits=14,decimal_places=2,default=50000)
    receipt_threshold=models.DecimalField(max_digits=14,decimal_places=2,default=10000)
    default_credit_limit=models.DecimalField(max_digits=14,decimal_places=2,null=True,blank=True)
    aged_hours=models.PositiveIntegerField(default=48)
    class Meta: db_table='masterdata_control_config'
    @classmethod
    def get(cls): return cls.objects.get_or_create(pk=1)[0]
class Attachment(models.Model):
    kind=models.CharField(max_length=50); record_ref=models.CharField(max_length=200,blank=True)
    storage_key=models.CharField(max_length=500); sha256=models.CharField(max_length=64,blank=True)
    size=models.PositiveIntegerField(default=0); mime=models.CharField(max_length=100,blank=True)
    uploaded_by=models.ForeignKey('accounts.User',null=True,on_delete=models.SET_NULL)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta: db_table='masterdata_attachment'
class Notification(models.Model):
    recipient=models.ForeignKey('accounts.User',on_delete=models.CASCADE,related_name='notifications')
    event=models.CharField(max_length=100); title=models.CharField(max_length=200); body=models.TextField(blank=True)
    ref=models.CharField(max_length=200,blank=True); read_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta: db_table='masterdata_notification'; ordering=['-created_at']
