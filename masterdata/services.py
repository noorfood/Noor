from decimal import Decimal
from django.core.exceptions import ValidationError
from .models import MasterRecord, norm_phone, ControlConfig
def find_by_phone(kind, phone):
    n=norm_phone(phone)
    return MasterRecord.objects.filter(kind=kind,phone_normalised=n,status='active').first() if n else None
def create_with_duplicate_check(kind,name,phone='',**kw):
    existing=find_by_phone(kind,phone)
    if existing: return existing, False
    return MasterRecord.objects.create(kind=kind,name=name,phone=phone,**kw), True
def check_credit(customer, amount, current_owed=Decimal('0'), override=False):
    limit=customer.credit_limit if customer and customer.credit_limit is not None else ControlConfig.get().default_credit_limit
    if limit is not None and not override and Decimal(current_owed)+Decimal(amount) > limit:
        raise ValidationError('Credit limit exceeded.')
    return True
def notify(recipient,event,title,body='',ref=''):
    from .models import Notification
    return Notification.objects.create(recipient=recipient,event=event,title=title,body=body,ref=ref)
