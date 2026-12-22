import hashlib, json, secrets
from django.db import models
from django.core.exceptions import ValidationError
class CustodyEntry(models.Model):
    material=models.CharField(max_length=100); custodian=models.CharField(max_length=200)
    quantity_delta=models.DecimalField(max_digits=14,decimal_places=3); unit=models.CharField(max_length=20,default='bags')
    reference_type=models.CharField(max_length=100); reference_id=models.CharField(max_length=100)
    human_reference=models.CharField(max_length=100,blank=True,db_index=True)
    signed_by=models.ForeignKey('accounts.User',null=True,on_delete=models.SET_NULL)
    signed_at=models.DateTimeField(auto_now_add=True); device_id=models.CharField(max_length=200,blank=True)
    signature_method=models.CharField(max_length=30,blank=True)
    previous_hash=models.CharField(max_length=64,blank=True); hash=models.CharField(max_length=64,blank=True,db_index=True)
    class Meta: db_table='ledger_custody_entry'; ordering=['id']
    def save(self,*a,**k):
        if self.pk: raise ValidationError('Custody entries are locked.')
        last=CustodyEntry.objects.order_by('-id').first()
        self.previous_hash=last.hash if last else ''
        payload=json.dumps([self.previous_hash,self.material,self.custodian,str(self.quantity_delta),self.unit,self.reference_type,self.reference_id,self.human_reference],sort_keys=True)
        self.hash=hashlib.sha256(payload.encode()).hexdigest(); super().save(*a,**k)
    def delete(self,*a,**k): raise ValidationError('Custody entries cannot be deleted.')
class ReceiptCode(models.Model):
    code=models.CharField(max_length=64,unique=True,default=secrets.token_urlsafe)
    reference=models.CharField(max_length=100); status=models.CharField(max_length=50); quantity=models.DecimalField(max_digits=14,decimal_places=3,default=0)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta: db_table='ledger_receipt_code'
class SigningChallenge(models.Model):
    user=models.ForeignKey('accounts.User',on_delete=models.CASCADE); device_id=models.CharField(max_length=200)
    nonce=models.CharField(max_length=128,unique=True,default=secrets.token_urlsafe); action=models.CharField(max_length=100)
    payload_hash=models.CharField(max_length=64,blank=True); expires_at=models.DateTimeField(); used_at=models.DateTimeField(null=True,blank=True)
    class Meta: db_table='ledger_signing_challenge'
