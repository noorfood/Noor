from datetime import date as date_type
from decimal import Decimal, InvalidOperation
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from accounts.models import User
from bag_stock.models import SalesManagerStock, SalesGoodsHandover
from bag_stock.services import count, weight, VALID_MATERIALS
from .models import ReportedSale, ReportedCustomerPayment


import logging
_log=logging.getLogger(__name__)
def _notify(event,**kw):
    """Fire a notification; never fail the business action (log + swallow).
    Savepoint so a notification DB error cannot poison the outer transaction."""
    try:
        from api_v1.notifications import notify_event
        with transaction.atomic():
            return notify_event(event,**kw)
    except Exception:
        _log.exception("notification failed: %s",event)
        return None

MAX_PRICE=Decimal('9999999999.99')
MAX_TOTAL=Decimal('999999999999.99')
def money(value, maximum):
    try:
        val=Decimal(str(value))
        if not val.is_finite() or val<=0 or val>maximum or val!=val.quantize(Decimal('.01')):raise ValueError
        return val
    except (InvalidOperation,ValueError,TypeError):raise ValidationError('Enter a valid amount greater than zero.')

def actor_for_sale(actor):
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or actor.role!='sales_manager':raise ValidationError('Only an active sales manager can record this.')
    return actor

def valid_date(value):
    if not isinstance(value,date_type) or value>timezone.localdate():raise ValidationError('Enter a valid date that is not in the future.')
    return value

@transaction.atomic
def record_sale(*,actor,key,date,material,pack_size_kg,packs,unit_price,buyer='',notes=''):
    actor=actor_for_sale(actor);valid_date(date)
    size=weight(pack_size_kg);packs=count(packs);price=money(unit_price,MAX_PRICE)
    if material not in VALID_MATERIALS or size is None or size>Decimal('999999.99'):raise ValidationError('Select a valid product and size.')
    if not isinstance(buyer,str) or len(buyer.strip())>200 or not isinstance(notes,str) or len(notes.strip())>1000:raise ValidationError('Enter a valid buyer and notes.')
    total=price*packs
    if total>MAX_TOTAL:raise ValidationError('Sale value is too large.')
    holding=SalesManagerStock.objects.select_for_update().filter(officer=actor,material=material,pack_size_kg=size).first()
    if holding is None or holding.packs<packs:raise ValidationError('Not enough recorded packs available to you.')
    if SalesGoodsHandover.objects.filter(recipient=actor,material=material,pack_size_kg=size,status='received',decided_at__date__gt=date).exists() or ReportedSale.objects.filter(recorded_by=actor,material=material,pack_size_kg=size,date__gt=date).exists():raise ValidationError('Date cannot be before later recorded goods or sales.')
    sale=ReportedSale.objects.create(request_key=key,date=date,material=material,pack_size_kg=size,packs=packs,unit_price=price,total=total,buyer=buyer.strip(),notes=notes.strip(),recorded_by=actor)
    holding.packs-=packs;holding.save(update_fields=['packs'])
    _notify('direct_sale_recorded',actor=actor,sender=actor,receiver=None,extra_roles=('gm','md'),
            reference=f'commerce:reported_sale:{sale.pk}',dedupe_suffix='recorded',
            payload={'material':material,'packs':packs,'total':str(total),
                     'commission_retained':str(sale.commission_amount),
                     'expected_company_amount':str(sale.expected_company_amount)})
    try:
        from api_v1.target_rewards import check_target_hits
        check_target_hits(actor.pk, sale.date)
    except Exception:
        _log.exception('target hit check failed')
    return sale

def _opening_money(user_id):
    """MD-entered opening money balance (money held before recording)."""
    from django.apps import apps
    from django.db.models import Sum
    try:
        OpeningBalance=apps.get_model('api_v1','OpeningBalance')
    except LookupError:
        return Decimal('0')
    return OpeningBalance.objects.filter(staff_id=user_id,balance_type='money').aggregate(n=Sum('delta'))['n'] or Decimal('0')

def money_available_to_send(actor):
    """Company money this person holds and has not already queued.

    Sales manager: expected company money from sales (own + team
    results) plus opening money, less receipts the GM recorded and
    less handovers already waiting. GM: money received from sales
    managers, bran cash and direct-sale company money, plus opening
    money, less receipts the MD recorded and handovers waiting.
    Sending more than this is blocked: nobody can send company
    money they do not hold.
    """
    from django.apps import apps
    from django.db.models import Sum
    from .models import MoneyHandover, MoneyHandoverReceipt
    def _sum(qs,field='amount'):
        return qs.aggregate(n=Sum(field))['n'] or Decimal('0')
    route='sales_to_gm' if actor.role=='sales_manager' else 'gm_to_md'
    receipts=_sum(MoneyHandoverReceipt.objects.filter(handover__sender_id=actor.pk,handover__route=route).exclude(corrections__status='approved'))
    queued_total=_sum(MoneyHandover.objects.filter(sender_id=actor.pk,route=route,status__in=('pending','review')))
    queued_receipts=_sum(MoneyHandoverReceipt.objects.filter(handover__sender_id=actor.pk,handover__route=route,handover__status__in=('pending','review')).exclude(corrections__status='approved'))
    queued=queued_total-queued_receipts
    opening=_opening_money(actor.pk)
    if actor.role=='sales_manager':
        expected=_sum(ReportedSale.objects.filter(recorded_by_id=actor.pk),'expected_company_amount')
        Result=apps.get_model('sales','SalesResult')
        expected+=_sum(Result.objects.filter(recorded_by_id=actor.pk,is_corrected=False),'net_due_to_company')
        return expected+opening-receipts-queued
    received=_sum(MoneyHandoverReceipt.objects.filter(actor_id=actor.pk,handover__route='sales_to_gm').exclude(corrections__status='approved'))
    BrandSale=apps.get_model('production','BrandSale')
    bran_cash=_sum(BrandSale.objects.filter(recorded_by_id=actor.pk),'amount_cash')
    Direct=apps.get_model('sales','DirectSalePayment')
    direct=_sum(Direct.objects.filter(recorded_by_id=actor.pk).exclude(status='rejected'),'expected_company_amount')
    return received+bran_cash+direct+opening-receipts-queued

@transaction.atomic
def record_customer_payment(*,sale_id,actor,key,date,amount,method,note=''):
    sale=ReportedSale.objects.select_for_update().get(pk=sale_id)
    actor=actor_for_sale(actor);valid_date(date)
    if sale.recorded_by_id!=actor.pk:raise ValidationError('Only the sales manager who recorded this sale can record its customer payment.')
    if date<sale.date:raise ValidationError('Payment date cannot be before the sale date.')
    if method not in ('cash','transfer'):raise ValidationError('Select a payment method.')
    if not isinstance(note,str) or len(note.strip())>500:raise ValidationError('Enter a valid note.')
    amount=money(amount,MAX_TOTAL)
    from django.db.models import Sum
    already=sale.customer_payments.aggregate(n=Sum('amount'))['n'] or Decimal('0')
    if already+amount>sale.total:raise ValidationError(f'This payment is more than the sale total still unpaid. Sale total is {sale.total}, already paid {already}.')
    payment=ReportedCustomerPayment.objects.create(request_key=key,sale=sale,date=date,method=method,amount=amount,note=note.strip(),recorded_by=actor)
    _notify('team_event',actor=actor,sender=actor,receiver=None,extra_roles=('gm',),
            reference=f'commerce:customer_payment:{payment.pk}',dedupe_suffix='recorded',
            payload={'sale_id':sale.pk,'amount':str(payment.amount),'method':method})
    return payment

@transaction.atomic
def _is_gm_actor(actor):
    if actor.role=='manager':return True
    try:
        from api_v1.role_management import cover_context
        ctx=cover_context(actor)
        return bool(ctx and ctx.get('covering_role')=='gm')
    except Exception:
        return False

def report_money_handover(*,actor,recipient_id,key,date,method,amount,reference='',note='',source=''):
    from .models import MoneyHandover, MoneyHandoverEvent
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or not (actor.role=='sales_manager' or _is_gm_actor(actor)):raise ValidationError('Only an active sales manager or general manager can report this.')
    recipient=User.objects.filter(pk=recipient_id,status='active').first()
    required_role='manager' if actor.role=='sales_manager' and not _is_gm_actor(actor) else 'md'
    if not recipient or recipient.pk==actor.pk or not (recipient.role==required_role or (required_role=='manager' and _is_gm_actor(recipient))):raise ValidationError('Select an active authorized recipient.')
    valid_date(date)
    if method not in ('cash','transfer'):raise ValidationError('Select a payment method.')
    if not isinstance(reference,str) or len(reference.strip())>150 or not isinstance(note,str) or len(note.strip())>500:raise ValidationError('Enter a valid reference and note.')
    amount=money(amount,MAX_TOTAL)
    if source=='bran':source='bran_money'
    if _is_gm_actor(actor) and source:
        if source not in ('direct_sales','sales_manager_money','bran_money'):raise ValidationError('Choose Direct sales, Sales Manager money or Bran.')
        from api_v1.balances import gm_money_pools
        held=Decimal(str(gm_money_pools(actor)[source]['available']))
    elif actor.role=='sales_manager':
        source='sales_manager_money';held=money_available_to_send(actor)
    else:
        source='';held=money_available_to_send(actor)
    if amount>held:raise ValidationError(f'You cannot send more company money than you hold. You hold {max(held,Decimal("0"))} that is not already waiting to be confirmed.')
    handover=MoneyHandover.objects.create(request_key=key,date=date,sender=actor,recipient=recipient,route='sales_to_gm' if actor.role=='sales_manager' and not _is_gm_actor(actor) else 'gm_to_md',source=source,method=method,amount=amount,reference=reference.strip(),note=note.strip())
    MoneyHandoverEvent.objects.create(handover=handover,kind='sent',actor=actor)
    _notify('money_waiting',actor=actor,sender=actor,receiver=recipient,
            reference=f'commerce:money_handover:{handover.pk}',dedupe_suffix='waiting',
            payload={'amount':str(handover.amount),'method':method,'route':handover.route,
                     'expected_amount':str(handover.expected_amount) if handover.expected_amount is not None else None,
                     'confirmation_flag':handover.confirmation_flag})
    if handover.confirmation_flag=='shortfall':
        _notify('money_disputed',actor=actor,sender=actor,receiver=recipient,extra_roles=('md',),
                reference=f'commerce:money_handover:{handover.pk}',dedupe_suffix='expected_shortfall',
                payload={'confirmation_flag':'shortfall','expected_amount':str(handover.expected_amount),'amount':str(handover.amount)})
    return handover

def _money_recipient(handover, actor):
    actor=User.objects.get(pk=actor.pk)
    expected='manager' if handover.route=='sales_to_gm' else 'md' if handover.route=='gm_to_md' else None
    if actor.status!='active' or actor.pk!=handover.recipient_id or not (actor.role==expected or (expected=='manager' and _is_gm_actor(actor))):
        raise ValidationError('Only the assigned authorized recipient can review this handover.')
    return actor

def _received_total(handover):
    from django.db.models import Sum
    return handover.receipts.exclude(corrections__status='approved').aggregate(total=Sum('amount'))['total'] or Decimal('0')

@transaction.atomic
def record_money_receipt(*,handover_id,actor,key,amount,note='',entry_type=''):
    from .models import MoneyHandover, MoneyHandoverEvent, MoneyHandoverReceipt
    h=MoneyHandover.objects.select_for_update().get(pk=handover_id)
    actor=_money_recipient(h,actor)
    if h.status not in ('pending','review'):raise ValidationError('This handover is no longer open.')
    if getattr(h,'dispute_stage','') in ('rejected_waiting_sender','against_waiting_md','with_gm_reconcile'):raise ValidationError('This money was rejected and is waiting: Confirm return, Against the return, then GM Settle.')
    if not isinstance(note,str) or len(note.strip())>500:raise ValidationError('Enter a valid note.')
    amount=money(amount,MAX_TOTAL)
    remaining=h.amount-_received_total(h)
    if amount>remaining:raise ValidationError('Receipt exceeds the amount still unconfirmed. Request review instead.')
    # Completing a handover put into review by the receiver needs a
    # resolution note; a correction-reopened handover (notes optional
    # everywhere) does not.
    if (h.status=='review' and amount==remaining and not note.strip()
            and h.events.filter(kind='review').exists()
            and not h.events.filter(kind='corrected',
                                    created_at__gt=h.events.filter(
                                        kind='review').latest(
                                        'created_at').created_at).exists()):
        raise ValidationError('Enter a note resolving the review before completing this handover.')
    if entry_type=='partial' and amount==remaining:raise ValidationError('This is full, not partial.')
    if entry_type=='full' and amount<remaining:raise ValidationError('This is partial, not full.')
    receipt=MoneyHandoverReceipt.objects.create(handover=h,request_key=key,actor=actor,amount=amount,note=note.strip())
    if entry_type=='partial' and amount<remaining:
        # Part-confirm decides the send: remainder returns to
        # the sender's Available (bran/direct/manager alike).
        h.status='partial';h.reason=note.strip();h.decided_at=timezone.now();h.decided_by=actor
        flag=h.evaluate_confirmation(_received_total(h))
        h.save(update_fields=['status','reason','decided_at','decided_by','variance_amount','confirmation_flag'])
        MoneyHandoverEvent.objects.create(handover=h,kind='confirmed',actor=actor,reason=note.strip())
    elif amount==remaining:
        h.status='confirmed';h.reason=note.strip();h.decided_at=timezone.now();h.decided_by=actor
        flag=h.evaluate_confirmation(_received_total(h))
        h.save(update_fields=['status','reason','decided_at','decided_by','variance_amount','confirmation_flag'])
        MoneyHandoverEvent.objects.create(handover=h,kind='confirmed',actor=actor,reason=note.strip())
        if flag=='shortfall':
            _notify('money_disputed',actor=actor,sender=h.sender,receiver=actor,extra_roles=('md',),
                    reference=f'commerce:money_handover:{h.pk}',dedupe_suffix='confirmed_shortfall',
                    payload={'confirmation_flag':'shortfall','expected_amount':str(h.expected_amount),'amount':str(h.amount)})
    _notify('money_confirmed',actor=actor,sender=h.sender,receiver=actor,
            extra_roles=('md',) if h.route=='gm_to_md' else (),
            reference=f'commerce:money_handover:{h.pk}',
            dedupe_suffix=f'{"confirmed" if h.status=="confirmed" else "partial"}:{receipt.pk}',
            payload={'amount':str(receipt.amount),'handover_amount':str(h.amount),'route':h.route,'partial':h.status!='confirmed'})
    return receipt

@transaction.atomic
def decide_money_handover(*,handover_id,actor,decision,reason=''):
    from .models import MoneyHandover, MoneyHandoverEvent, MoneyHandoverReceipt
    h=MoneyHandover.objects.select_for_update().get(pk=handover_id)
    actor=_money_recipient(h,actor)
    if decision not in ('confirmed','review'):raise ValidationError('Select a valid action.')
    if decision=='review':
        # Sarah 2026-12-30: rejecting money goes back to the sender.
        from api_v1.handover_ops import reject_handover
        from api_v1 import enforcement as _E
        from api_v1.auth import role_of as _role_of
        try:
            return reject_handover('money-handovers', h.pk,
                                   {'reason': reason}, actor,
                                   _role_of(actor))
        except _E.ApiError as e:
            raise ValidationError(e.message)
    if getattr(h,'dispute_stage','') in ('rejected_waiting_sender','against_waiting_md','with_gm_reconcile'):raise ValidationError('This money was rejected and is waiting: Confirm return, Against the return, then GM Settle.')
    if h.status not in ('pending','review') or (h.status=='review' and decision!='confirmed'):raise ValidationError('This action is no longer available.')
    if not isinstance(reason,str) or len(reason.strip())>500 or ((decision=='review' or h.status=='review') and not reason.strip()):raise ValidationError('Enter a reason for review or resolution.')
    if decision=='confirmed':
        remaining=h.amount-_received_total(h)
        if remaining<=0:raise ValidationError('There is no unconfirmed amount.')
        MoneyHandoverReceipt.objects.create(handover=h,actor=actor,amount=remaining,note=reason.strip())
    h.status=decision;h.reason=reason.strip();h.decided_at=timezone.now();h.decided_by=actor
    flag=h.evaluate_confirmation(_received_total(h)) if decision=='confirmed' else ''
    h.save(update_fields=['status','reason','decided_at','decided_by','variance_amount','confirmation_flag'])
    MoneyHandoverEvent.objects.create(handover=h,kind=decision,actor=actor,reason=reason.strip())
    if flag=='shortfall':
        _notify('money_disputed',actor=actor,sender=h.sender,receiver=actor,extra_roles=('md',),
                reference=f'commerce:money_handover:{h.pk}',dedupe_suffix='confirmed_shortfall',
                payload={'confirmation_flag':'shortfall','expected_amount':str(h.expected_amount),'amount':str(h.amount)})
    _notify('money_confirmed' if decision=='confirmed' else 'money_disputed',actor=actor,
            sender=h.sender,receiver=actor,
            extra_roles=('md',) if (decision!='confirmed' or h.route=='gm_to_md') else (),
            reference=f'commerce:money_handover:{h.pk}',dedupe_suffix=f'decision:{decision}:{h.decided_at.isoformat() if h.decided_at else ""}',
            payload={'amount':str(h.amount),'route':h.route,'reason':h.reason})
    return h

@transaction.atomic
def report_payment_allocation(*,actor,payment_id,handover_id,key,amount,note=''):
    """Link reports only. Row locks protect both limits on supported databases."""
    from django.db.models import Sum
    from .models import MoneyHandover, ReportedPaymentAllocation
    actor=actor_for_sale(actor)
    # Always lock payment before handover to reduce inconsistent lock order.
    payment=ReportedCustomerPayment.objects.select_for_update().get(pk=payment_id)
    h=MoneyHandover.objects.select_for_update().get(pk=handover_id)
    if payment.recorded_by_id!=actor.pk or h.sender_id!=actor.pk or h.route!='sales_to_gm':
        raise ValidationError('Only your own customer payment and sales-to-GM handover can be linked.')
    if not isinstance(note,str) or len(note.strip())>500:raise ValidationError('Enter a valid note.')
    amount=money(amount,MAX_TOTAL)
    p_total=payment.handover_allocations.exclude(corrections__status='approved').aggregate(n=Sum('amount'))['n'] or Decimal('0')
    h_total=h.payment_allocations.exclude(corrections__status='approved').aggregate(n=Sum('amount'))['n'] or Decimal('0')
    if amount>payment.amount-p_total or amount>h.amount-h_total:
        raise ValidationError('Amount exceeds the remaining unlinked amount on the payment or handover.')
    return ReportedPaymentAllocation.objects.create(request_key=key,payment=payment,handover=h,amount=amount,recorded_by=actor,note=note.strip())


@transaction.atomic
def request_money_correction(*,actor,handover_id,kind,target_id,key,reason):
    from .models import MoneyHandover, MoneyHandoverReceipt, ReportedPaymentAllocation, MoneyCorrectionRequest
    actor=User.objects.get(pk=actor.pk)
    h=MoneyHandover.objects.select_for_update().get(pk=handover_id)
    roles={'sales_to_gm':('sales_manager','manager'),'gm_to_md':('manager','md')}.get(h.route)
    allowed=roles and ((actor.pk==h.sender_id and actor.role==roles[0]) or (actor.pk==h.recipient_id and actor.role==roles[1]))
    if actor.status!='active' or not allowed:
        raise ValidationError('Only an active authorized handover participant can request a correction.')
    if not isinstance(reason,str) or not reason.strip() or len(reason.strip())>500:raise ValidationError('Enter a reason.')
    if kind=='receipt':
        target=MoneyHandoverReceipt.objects.filter(pk=target_id,handover=h).first();field='receipt'
    elif kind=='allocation':
        target=ReportedPaymentAllocation.objects.filter(pk=target_id,handover=h).first();field='allocation'
    else:raise ValidationError('Select a valid record.')
    if not target:raise ValidationError('Record not found for this handover.')
    if target.corrections.filter(status__in=['pending','approved']).exists():raise ValidationError('This record already has a pending or approved correction.')
    correction=MoneyCorrectionRequest.objects.create(request_key=key,handover=h,requested_by=actor,reason=reason.strip(),**{field:target})
    _other=h.recipient if actor.pk==h.sender_id else h.sender
    _notify('correction_requested',actor=actor,sender=actor,receiver=_other,extra_roles=('md','gm'),
            reference=f'commerce:money_correction:{correction.pk}',dedupe_suffix='requested',
            payload={'handover_id':h.pk,'kind':kind,'reason':correction.reason})
    return correction

@transaction.atomic
def decide_money_correction(*,actor,correction_id,decision,note=''):
    from .models import MoneyHandover, MoneyHandoverEvent, MoneyCorrectionRequest
    actor=User.objects.get(pk=actor.pk)
    c=MoneyCorrectionRequest.objects.select_for_update().get(pk=correction_id)
    if actor.status!='active' or actor.role!='md':raise ValidationError('Only an active MD can review corrections.')
    original_actor=c.receipt.actor_id if c.receipt_id else c.allocation.recorded_by_id
    if actor.pk in (c.requested_by_id,original_actor):raise ValidationError('A different MD must review this request.')
    if c.status!='pending' or decision not in ('approved','rejected'):raise ValidationError('This request is no longer awaiting a decision.')
    if not isinstance(note,str) or len(note.strip())>500:raise ValidationError('Enter a valid decision note.')
    # Match the allocation creation lock order: payment then handover.
    if c.allocation_id:ReportedCustomerPayment.objects.select_for_update().get(pk=c.allocation.payment_id)
    h=MoneyHandover.objects.select_for_update().get(pk=c.handover_id)
    if (c.receipt_id and c.receipt.handover_id!=h.pk) or (c.allocation_id and c.allocation.handover_id!=h.pk):raise ValidationError('Correction target does not belong to this handover.')
    if decision=='approved' and ((c.receipt_id and c.receipt.corrections.filter(status='approved').exists()) or (c.allocation_id and c.allocation.corrections.filter(status='approved').exists())):
        raise ValidationError('This record was already corrected.')
    c.status=decision;c.decision_note=note.strip();c.decided_by=actor;c.decided_at=timezone.now()
    c.save(update_fields=['status','decision_note','decided_by','decided_at'])
    if decision=='approved' and c.receipt_id:
        h.status='review';h.reason='Receipt correction approved';h.decided_at=timezone.now();h.decided_by=actor
        h.save(update_fields=['status','reason','decided_at','decided_by'])
        MoneyHandoverEvent.objects.create(handover=h,kind='corrected',actor=actor,reason=note.strip())
    _notify('correction_decided',actor=actor,sender=c.requested_by,receiver=actor,
            extra_users=(c.requested_by,),
            reference=f'commerce:money_correction:{c.pk}',dedupe_suffix=f'decided:{decision}',
            payload={'handover_id':h.pk,'decision':decision,'note':c.decision_note})
    return c
