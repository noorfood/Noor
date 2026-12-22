import re
from django.db import models
def norm_phone(p): return re.sub(r'\D','',p or '')
class MasterRecord(models.Model):
    KINDS=[(k,k.title()) for k in ['supplier','cleaner','customer','transporter','receiver','machine','warehouse']]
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
    def save(self,*a,**k):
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
