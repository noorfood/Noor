from decimal import Decimal, InvalidOperation
from datetime import datetime
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from procurement.models import MATERIAL_CHOICES
from .models import BagPosition,BagMovement,CleaningJob,CleaningReturn,ProductionTransfer,ProductionHolding,PowderHolding,MillingRecord,PackagingRecord,SHIFT_CHOICES,FinishedProductionStock,FinishedStoreStock,FinishedHandover,FinishedStockEvent,FinishedPartialReceipt,FinishedPartialReturn,FinishedReviewNote,FinishedStoreCount,SalesManagerStock,SalesGoodsHandover,SalesGoodsEvent
from accounts.models import User

VALID_MATERIALS={value for value,_ in MATERIAL_CHOICES}
LOCATIONS={'raw_store','cleaning','clean_store','transit','production'}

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

def _dispute_reject(resource, obj, actor, reason):
    # Sarah 2026-12-30: website reject = same flow as the app.
    from api_v1.handover_ops import reject_handover
    from api_v1 import enforcement as _E
    from api_v1.auth import role_of as _role_of
    try:
        return reject_handover(resource, obj.pk, {'reason': reason},
                               actor, _role_of(actor))
    except _E.ApiError as e:
        raise ValidationError(e.message)

def _guard_dispute(obj):
    if getattr(obj, 'dispute_stage', '') in (
            'rejected_waiting_sender', 'against_waiting_md',
            'with_gm_reconcile'):
        raise ValidationError(
            'This handover was rejected and is waiting: Confirm '
            'return, Against the return, then GM Settle. It cannot '
            'be changed until it closes.')

def count(value,allow_zero=False):
    if isinstance(value,bool): raise ValidationError('Enter a whole number of bags.')
    try:
        n=int(value)
        if str(n)!=str(value) or n<0 or (n==0 and not allow_zero) or n>2147483647: raise ValueError
        return n
    except (ValueError,TypeError,OverflowError): raise ValidationError('Enter a whole number of bags.')

def weight(value,allow_zero=False):
    if value in (None,''): return None
    try:
        x=Decimal(str(value))
        if not x.is_finite() or x<0 or (not allow_zero and x==0) or x>Decimal('9999999999.99') or x!=x.quantize(Decimal('.01')): raise ValueError
        return x
    except (ValueError,TypeError,InvalidOperation): raise ValidationError('Enter a valid weight greater than zero.')

def _post(*,material,source,destination,bags,date,actor,kind,**reference):
    bags=count(bags)
    if material not in VALID_MATERIALS or source==destination or (source and source not in LOCATIONS) or (destination and destination not in LOCATIONS) or not (source or destination): raise ValidationError('Invalid stock movement.')
    locs=sorted(filter(None,[source,destination]))
    for loc in locs: BagPosition.objects.get_or_create(material=material,location=loc)
    positions={p.location:p for p in BagPosition.objects.select_for_update().filter(material=material,location__in=locs).order_by('location')}
    if source:
        if positions[source].bags<bags: raise ValidationError('Not enough available bags.')
        positions[source].bags-=bags; positions[source].save(update_fields=['bags'])
    if destination:
        positions[destination].bags+=bags; positions[destination].save(update_fields=['bags'])
    return BagMovement.objects.create(material=material,from_location=source or '',to_location=destination or '',bags=bags,occurred_on=date,recorded_by=actor,kind=kind,**reference)

@transaction.atomic
def post_receipt(receipt,actor):
    return _post(material=receipt.material_type,source=None,destination='raw_store',bags=receipt.num_bags,date=receipt.date,actor=actor,kind='receipt',receipt=receipt)

@transaction.atomic
def send_to_cleaner(*,key,date,material,cleaner,bags,weight_kg,actor):
    bags=count(bags); measured=weight(weight_kg)
    if not cleaner.strip(): raise ValidationError('Enter the cleaner’s name.')
    job=CleaningJob.objects.create(request_key=key,date=date,material=material,cleaner=cleaner.strip(),issued_bags=bags,weight_kg=measured,issued_by=actor)
    _post(material=material,source='raw_store',destination='cleaning',bags=bags,date=date,actor=actor,kind='cleaning_issue',cleaning_job=job)
    return job

@transaction.atomic
def receive_from_cleaner(*,key,job_id,date,clean_bags,clean_weight_kg,loss_weight_kg,is_final,actor,reason=''):
    clean_bags=count(clean_bags,allow_zero=True)
    cw,loss=weight(clean_weight_kg),weight(loss_weight_kg,allow_zero=True)
    if not isinstance(is_final, bool): raise ValidationError('Select partial or final return.')
    if not is_final and clean_bags == 0: raise ValidationError('Enter the clean bags received for a partial return.')
    job=CleaningJob.objects.select_for_update().get(pk=job_id)
    if job.status == 'closed': raise ValidationError('This cleaning record is closed.')
    if date<job.date: raise ValidationError('Date cannot be before the material was sent.')
    if job.returns.filter(date__gt=date).exists(): raise ValidationError('Date cannot be before an earlier recorded return.')
    if clean_bags==0 and cw is not None: raise ValidationError('Clean weight requires at least one clean bag.')
    returned=CleaningReturn.objects.create(request_key=key,job=job,date=date,clean_bags=clean_bags,clean_weight_kg=cw,loss_weight_kg=loss,is_final=is_final,received_by=actor,reason=str(reason or '').strip()[:500])
    if clean_bags:
        # Bags come out of the with-cleaner balance. An over-return
        # (more clean bags than were sent) is recorded and flagged
        # below, never blocked: only the balance that exists moves
        # out of 'cleaning', the excess is credited to clean_store
        # with no source so the difference stays visible.
        _cleaning=BagPosition.objects.filter(material=job.material,location='cleaning').first()
        _from_cleaning=min(clean_bags,_cleaning.bags if _cleaning else 0)
        if _from_cleaning: _post(material=job.material,source='cleaning',destination='clean_store',bags=_from_cleaning,date=date,actor=actor,kind='cleaning_output',cleaning_job=job,cleaning_return=returned)
        if clean_bags>_from_cleaning: _post(material=job.material,source=None,destination='clean_store',bags=clean_bags-_from_cleaning,date=date,actor=actor,kind='cleaning_output',cleaning_job=job,cleaning_return=returned)
    from django.db.models import Sum
    total=job.returns.aggregate(n=Sum('clean_bags'))['n'] or 0
    if is_final:
        job.status='closed'
        # A count difference is a prompt to review, never a calculated loss.
        job.counts_differ=(total != job.issued_bags)
        job.save(update_fields=['status','counts_differ'])
        if job.counts_differ:
            _notify('cleaning_count_difference',actor=actor,sender=job.issued_by,receiver=actor,
                    reference=f'bag_stock:cleaning_job:{job.pk}',dedupe_suffix='count_difference',
                    payload={'cleaner':job.cleaner,'material':job.material,'material_type':job.material,'sent_bags':job.issued_bags,'issued_bags':job.issued_bags,'quantity_sent':job.issued_bags,'total_received':total,'returned_bags':total,'shortfall':max(job.issued_bags-total,0),'shortfall_bags':max(job.issued_bags-total,0),'over_received':max(total-job.issued_bags,0),'over_issued':total>job.issued_bags,'reason':returned.reason})
    else:
        # Owner 2026-12-27: Partial stays In Progress until a Final receive.
        job.status='in_progress'; job.counts_differ=(total>job.issued_bags)
        job.save(update_fields=['status','counts_differ'])
        if job.counts_differ:
            _notify('cleaning_count_difference',actor=actor,sender=job.issued_by,receiver=actor,
                    reference=f'bag_stock:cleaning_job:{job.pk}',dedupe_suffix=f'over_received:{total}',
                    payload={'cleaner':job.cleaner,'material':job.material,'material_type':job.material,'sent_bags':job.issued_bags,'issued_bags':job.issued_bags,'quantity_sent':job.issued_bags,'total_received':total,'returned_bags':total,'shortfall':0,'shortfall_bags':0,'over_received':total-job.issued_bags,'over_issued':True,'reason':returned.reason})
    return returned

@transaction.atomic
def send_to_production(*,key,date,material,bags,weight_kg,sender,recipient):
    bags=count(bags); measured=weight(weight_kg)
    if recipient.status!='active' or recipient.role!='production_officer' or sender.pk==recipient.pk: raise ValidationError('Select an active production officer.')
    # Owner 2026-12-26: sending only queues the handover; bags remain in
    # the sender's clean-store balance until the receiver accepts.
    clean=BagPosition.objects.filter(material=material,location='clean_store').first()
    from django.db.models import Sum as _Sum
    _queued=ProductionTransfer.objects.filter(material=material,status='pending').aggregate(n=_Sum('bags'))['n'] or 0
    if clean is None or clean.bags-_queued<bags: raise ValidationError('Not enough available bags.')
    transfer=ProductionTransfer.objects.create(request_key=key,date=date,material=material,bags=bags,weight_kg=measured,sent_by=sender,recipient=recipient)
    _notify('handover_waiting',actor=sender,sender=sender,receiver=recipient,
            reference=f'bag_stock:production_transfer:{transfer.pk}',dedupe_suffix='waiting',
            payload={'material':material,'bags':bags})
    return transfer

@transaction.atomic
def decide_transfer(*,transfer_id,actor,accept,reason=''):
    transfer=ProductionTransfer.objects.select_for_update().get(pk=transfer_id)
    if actor.pk!=transfer.recipient_id or actor.status!='active' or actor.role!='production_officer': raise ValidationError('Only the assigned production officer can confirm this handover.')
    if transfer.status not in ('pending','partial'): raise ValidationError('This handover has already been reviewed.')
    _guard_dispute(transfer)
    if not accept:
        if not reason.strip(): raise ValidationError('Enter a reason for rejecting the handover.')
        return _dispute_reject('production-handovers', transfer, actor, reason)
    if accept and transfer.status!='pending': raise ValidationError('Part of this handover was already received. Accept the rest in the app.')
    if accept:
        User.objects.select_for_update().get(pk=actor.pk)
        # Sender stock must cover the handover; no phantom credit.
        _post(material=transfer.material,source='clean_store',destination='production',bags=transfer.bags,date=timezone.localdate(),actor=actor,kind='production_accepted',transfer=transfer)
        holding,_=ProductionHolding.objects.get_or_create(officer=actor,material=transfer.material)
        holding.bags+=transfer.bags
        holding.save(update_fields=['bags'])
    transfer.status='accepted';transfer.decision_by=actor;transfer.decided_at=timezone.now();transfer.rejection_reason=''
    transfer.save(update_fields=['status','decision_by','decided_at','rejection_reason'])
    _notify('handover_accepted',actor=actor,
            sender=transfer.sent_by,receiver=actor,
            reference=f'bag_stock:production_transfer:{transfer.pk}',dedupe_suffix=transfer.status,
            payload={'material':transfer.material,'bags':transfer.bags,'reason':transfer.rejection_reason})
    return transfer


def _production_actor(actor, material, shift, date):
    locked=User.objects.select_for_update().get(pk=actor.pk)
    if locked.status!='active' or locked.role!='production_officer': raise ValidationError('Only an active production officer can record production.')
    if material not in VALID_MATERIALS or shift not in dict(SHIFT_CHOICES): raise ValidationError('Select a valid material and shift.')
    if date>timezone.localdate(): raise ValidationError('Date cannot be in the future.')
    # Keep this development ledger in chronological order; later-dated work must
    # not make stock available to an earlier transaction.
    if FinishedHandover.objects.filter(sent_by=locked,material=material,date__gt=date).exists(): raise ValidationError('Date cannot be before a later finished-goods handover.')
    for model in (MillingRecord,PackagingRecord):
        if model.objects.filter(officer=locked,material=material,date__gt=date).exists(): raise ValidationError('Date cannot be before a later production record.')
    return locked

@transaction.atomic
def record_milling(*,key,date,material,shift,bags,input_weight_kg,powder_kg,machine,actor,powder_bags=None):
    actor=_production_actor(actor,material,shift,date)
    bags=count(bags); input_weight=weight(input_weight_kg); powder=weight(powder_kg)
    if powder is None: raise ValidationError('Enter the powder produced.')
    powder_bags=count(powder_bags) if powder_bags not in (None,'') else None
    if ProductionTransfer.objects.filter(recipient=actor,material=material,status='accepted',date__gt=date).exists(): raise ValidationError('Date cannot be before a later confirmed handover.')
    holding,_=ProductionHolding.objects.get_or_create(officer=actor,material=material)
    if holding.bags<bags: raise ValidationError('Not enough clean bags available to you.')
    record=MillingRecord.objects.create(request_key=key,date=date,material=material,shift=shift,bags=bags,input_weight_kg=input_weight,powder_kg=powder,powder_bags=powder_bags,machine='',officer=actor)
    _post(material=material,source='production',destination=None,bags=bags,date=date,actor=actor,kind='milling_input',milling=record)
    holding.bags-=bags;holding.save(update_fields=['bags'])
    stock,_=PowderHolding.objects.get_or_create(officer=actor,material=material)
    if stock.kg is not None:
        stock.kg+=powder
        stock.save(update_fields=['kg'])
    _notify('production_recorded',actor=actor,sender=actor,receiver=actor,extra_roles=('gm',),
            reference=f'bag_stock:milling_record:{record.pk}',dedupe_suffix='recorded',
            payload={'material':material,'bags':bags,'shift':shift})
    return record

@transaction.atomic
def record_packaging(*,key,date,material,shift,powder_used_kg,packs,pack_size_kg,actor,powder_used_bags=None):
    actor=_production_actor(actor,material,shift,date)
    size=weight(pack_size_kg); packs=count(packs); used=(size*packs if size is not None and packs else None)  # client flour ignored, locked calculation
    if size is None: raise ValidationError('Enter the pack size.')
    bags_used=None
    if size>Decimal('999999.99'): raise ValidationError('Enter a valid pack size.')
    # A new-path milling record establishes this officer's powder holding.
    # Absence of a ledger is not proof of zero; opening stock requires reconciliation.
    stock=PowderHolding.objects.filter(officer=actor,material=material).first()
    if stock is None: raise ValidationError('No powder record exists for this material.')
    if used is not None and stock.kg is not None and used>stock.kg: raise ValidationError('Not enough recorded powder available to you.')
    record=PackagingRecord.objects.create(request_key=key,date=date,material=material,shift=shift,powder_used_kg=used,powder_used_bags=bags_used,packs=packs,pack_size_kg=size,officer=actor)
    if stock.kg is not None:
        stock.kg=stock.kg-used if used is not None else None
        stock.save(update_fields=['kg'])
    finished,_=FinishedProductionStock.objects.get_or_create(officer=actor,material=material,pack_size_kg=size)
    finished.packs+=packs;finished.save(update_fields=['packs'])
    FinishedStockEvent.objects.create(material=material,pack_size_kg=size,packs=packs,kind='packaged',recorded_by=actor,occurred_on=date,packaging=record)
    _notify('finished_recorded',actor=actor,sender=actor,receiver=actor,extra_roles=('gm',),
            reference=f'bag_stock:packaging_record:{record.pk}',dedupe_suffix='recorded',
            payload={'material':material,'packs':packs,'pack_size_kg':str(size)})
    return record


@transaction.atomic
def send_finished(*,key,date,material,pack_size_kg,packs,recipient,sender):
    sender=User.objects.select_for_update().get(pk=sender.pk)
    if sender.status!='active' or sender.role!='production_officer': raise ValidationError('Only an active production officer can send finished goods.')
    recipient=User.objects.get(pk=recipient.pk)
    if recipient.status!='active' or recipient.role!='store_officer' or recipient.store_type!='finished' or recipient.pk==sender.pk: raise ValidationError('Select an active finished-goods store officer.')
    size=weight(pack_size_kg);packs=count(packs)
    if material not in VALID_MATERIALS or size is None or size>Decimal('999999.99'): raise ValidationError('Select a valid product and size.')
    if date>timezone.localdate(): raise ValidationError('Date cannot be in the future.')
    if PackagingRecord.objects.filter(officer=sender,material=material,pack_size_kg=size,date__gt=date).exists() or FinishedHandover.objects.filter(sent_by=sender,material=material,pack_size_kg=size,date__gt=date).exists(): raise ValidationError('Date cannot be before a later production or handover record.')
    stock=FinishedProductionStock.objects.filter(officer=sender,material=material,pack_size_kg=size).first()
    from django.db.models import Sum as _Sum
    _queued=sum(_remaining(h) for h in FinishedHandover.objects.filter(sent_by=sender,material=material,pack_size_kg=size,status__in=('pending','partial','disputed')))
    if stock is None or packs>stock.packs-_queued: raise ValidationError('Not enough recorded packs available to send.')
    # Owner 2026-12-26: packs stay with production until the finished
    # store accepts; send only queues the handover.
    obj=FinishedHandover.objects.create(request_key=key,date=date,material=material,pack_size_kg=size,packs=packs,sent_by=sender,recipient=recipient)
    FinishedStockEvent.objects.create(material=material,pack_size_kg=size,packs=packs,kind='sent',recorded_by=sender,occurred_on=date,handover=obj)
    _notify('handover_waiting',actor=sender,sender=sender,receiver=recipient,
            reference=f'bag_stock:finished_handover:{obj.pk}',dedupe_suffix='waiting',
            payload={'material':material,'packs':packs,'pack_size_kg':str(size)})
    return obj

def _remaining(obj):
    return obj.packs-obj.received_packs-obj.returned_packs

def _finished_receiver(obj, actor):
    actor=User.objects.get(pk=actor.pk)
    if actor.pk!=obj.recipient_id or actor.status!='active' or actor.role!='store_officer' or actor.store_type!='finished': raise ValidationError('Only the assigned finished-goods store officer can record this receipt.')
    return actor

@transaction.atomic
def receive_finished(*,handover_id,actor,key,packs,is_final,reason=''):
    obj=FinishedHandover.objects.select_for_update().get(pk=handover_id)
    actor=_finished_receiver(obj,actor)
    if obj.status not in ('pending','partial','disputed'): raise ValidationError('This handover is closed.')
    _guard_dispute(obj)
    if not isinstance(is_final,bool): raise ValidationError('Select partial or final receipt.')
    packs=count(packs);remaining=_remaining(obj)
    if packs>remaining: raise ValidationError('Packs received cannot exceed the unaccounted amount.')
    if not is_final and packs==remaining: raise ValidationError('Select final receipt when all remaining packs are received.')
    if is_final and packs<remaining and not reason.strip(): raise ValidationError('Enter a reason for the difference.')
    receipt=FinishedPartialReceipt.objects.create(request_key=key,handover=obj,packs=packs,is_final=is_final,recorded_by=actor)
    # Accepted packs move production -> finished store now.
    prod_stock=FinishedProductionStock.objects.select_for_update().filter(officer_id=obj.sent_by_id,material=obj.material,pack_size_kg=obj.pack_size_kg).first()
    if prod_stock is None or prod_stock.packs<packs: raise ValidationError('The sender does not hold enough recorded packs for this receipt. It has not been recorded; ask the MD to check the opening balance.')
    prod_stock.packs-=packs;prod_stock.save(update_fields=['packs'])
    FinishedStoreStock.objects.get_or_create(material=obj.material,pack_size_kg=obj.pack_size_kg)
    stock=FinishedStoreStock.objects.select_for_update().get(material=obj.material,pack_size_kg=obj.pack_size_kg)
    stock.packs+=packs;stock.save(update_fields=['packs'])
    FinishedStockEvent.objects.create(material=obj.material,pack_size_kg=obj.pack_size_kg,packs=packs,kind='received',recorded_by=actor,occurred_on=obj.date,handover=obj,receipt=receipt)
    obj.received_packs+=packs
    if is_final and _remaining(obj)>0:
        obj.status='disputed';obj.reason=reason.strip();obj.decision_by=actor;obj.decided_at=timezone.now()
    elif obj.status!='disputed':obj.status='accepted' if _remaining(obj)==0 else 'partial'
    if obj.status=='accepted':obj.decision_by=actor;obj.decided_at=timezone.now()
    obj.save(update_fields=['received_packs','status','reason','decision_by','decided_at'])
    _ev={'accepted':'handover_accepted','partial':'handover_partial','disputed':'handover_disputed'}.get(obj.status)
    if _ev:
        _notify(_ev,actor=actor,sender=obj.sent_by,receiver=actor,
                extra_roles=('md',) if obj.status=='disputed' else (),
                reference=f'bag_stock:finished_handover:{obj.pk}',dedupe_suffix=f'{obj.status}:{receipt.pk}',
                payload={'material':obj.material,'packs':obj.packs,'received_packs':obj.received_packs,'reason':obj.reason})
    return receipt

@transaction.atomic
def flag_finished(*,handover_id,actor,reason):
    # Sarah 2026-12-30: flagging a problem is rejecting with a
    # reason; the record goes back to the sender (Confirm return /
    # Against the return).
    obj=FinishedHandover.objects.select_for_update().get(pk=handover_id)
    actor=_finished_receiver(obj,actor)
    if not reason.strip(): raise ValidationError('Enter a reason for rejecting.')
    return _dispute_reject('finished-handovers', obj, actor, reason)

@transaction.atomic
def return_finished(*,handover_id,actor,key,packs):
    obj=FinishedHandover.objects.select_for_update().get(pk=handover_id)
    actor=User.objects.select_for_update().get(pk=actor.pk)
    if actor.pk!=obj.sent_by_id or actor.status!='active' or actor.role!='production_officer': raise ValidationError('Only the sender can confirm the returned goods.')
    if obj.status!='disputed': raise ValidationError('This handover is not under review.')
    _guard_dispute(obj)
    packs=count(packs)
    if packs>_remaining(obj): raise ValidationError('Packs returned cannot exceed the unaccounted amount.')
    returned=FinishedPartialReturn.objects.create(request_key=key,handover=obj,packs=packs,recorded_by=actor)
    # Returned packs never left production (deducted only on accept),
    # so there is nothing to credit back.
    FinishedStockEvent.objects.create(material=obj.material,pack_size_kg=obj.pack_size_kg,packs=packs,kind='returned',recorded_by=actor,occurred_on=obj.date,handover=obj,goods_return=returned)
    obj.returned_packs+=packs;obj.returned_by=actor;obj.returned_at=timezone.now();obj.save(update_fields=['returned_packs','returned_by','returned_at'])
    _notify('returns_waiting',actor=actor,sender=obj.sent_by,receiver=obj.recipient,
            reference=f'bag_stock:finished_handover:{obj.pk}',dedupe_suffix=f'returned:{returned.pk}',
            payload={'material':obj.material,'packs':obj.packs,'returned_packs':obj.returned_packs})
    return returned

@transaction.atomic
def resolve_finished(*,handover_id,actor,note=''):
    obj=FinishedHandover.objects.select_for_update().get(pk=handover_id)
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or actor.role not in ('manager','md'): raise ValidationError('Only management can close this review.')
    if obj.status!='disputed': raise ValidationError('This handover is not under review.')
    _guard_dispute(obj)
    if _remaining(obj)!=0: raise ValidationError('All packs must be accounted for before closing the review.')
    note=note or ''
    obj.status='accepted' if obj.returned_packs==0 else ('returned' if obj.received_packs==0 else 'resolved')
    obj.resolved_by=actor;obj.resolved_at=timezone.now();obj.resolution_note=(note or '').strip()
    obj.save(update_fields=['status','resolved_by','resolved_at','resolution_note'])
    _notify('handover_accepted',actor=actor,sender=obj.sent_by,receiver=obj.recipient,
            extra_users=(obj.sent_by,obj.recipient),
            reference=f'bag_stock:finished_handover:{obj.pk}',dedupe_suffix='resolved',
            payload={'material':obj.material,'packs':obj.packs,'status':obj.status,'resolution_note':obj.resolution_note})
    return obj

@transaction.atomic
def add_finished_review_note(*,handover_id,actor,key,note):
    obj=FinishedHandover.objects.select_for_update().get(pk=handover_id)
    actor=User.objects.get(pk=actor.pk)
    involved=(actor.role=='production_officer' and actor.pk==obj.sent_by_id) or (actor.role=='store_officer' and actor.store_type=='finished' and actor.pk==obj.recipient_id)
    if actor.status!='active' or not (involved or actor.role in ('manager','md')): raise ValidationError('Only the people involved or management can add a review note.')
    if obj.status!='disputed': raise ValidationError('This handover is not under review.')
    if not isinstance(note,str) or not note.strip() or len(note.strip())>1000: raise ValidationError('Enter a review note of up to 1,000 characters.')
    return FinishedReviewNote.objects.create(request_key=key,handover=obj,note=note.strip(),recorded_by=actor)

@transaction.atomic
def record_finished_store_count(*,actor,key,material,pack_size_kg,counted_packs,counted_at,scope,note=''):
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or not (actor.role in ('manager','md') or (actor.role=='store_officer' and actor.store_type=='finished')): raise ValidationError('Only the finished-goods store officer or management can record a store count.')
    size=weight(pack_size_kg)
    if material not in VALID_MATERIALS or size is None or size>Decimal('999999.99'): raise ValidationError('Select a valid product and size.')
    counted=count(counted_packs,allow_zero=True)
    if not isinstance(counted_at, datetime) or timezone.is_naive(counted_at) or counted_at>timezone.now(): raise ValidationError('Enter a valid count time that is not in the future.')
    if not isinstance(scope,str) or not scope.strip() or len(scope.strip())>300: raise ValidationError('Describe what was counted.')
    if not isinstance(note,str) or len(note.strip())>1000: raise ValidationError('Note must be at most 1,000 characters.')
    position=FinishedStoreStock.objects.select_for_update().filter(material=material,pack_size_kg=size).first()
    count_obj=FinishedStoreCount.objects.create(request_key=key,material=material,pack_size_kg=size,counted_packs=counted,counted_at=counted_at,scope=scope.strip(),note=note.strip(),recorded_balance=position.packs if position else None,recorded_by=actor)
    if count_obj.recorded_balance is not None and counted!=count_obj.recorded_balance:
        _notify('discrepancy',actor=actor,sender=actor,receiver=actor,extra_roles=('gm','md'),
                reference=f'bag_stock:finished_store_count:{count_obj.pk}',dedupe_suffix='count_difference',
                payload={'material':material,'counted_packs':counted,'recorded_balance':count_obj.recorded_balance})
    return count_obj

@transaction.atomic
def send_sales_goods(*,actor,key,date,material,pack_size_kg,packs,recipient):
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or actor.role!='store_officer' or actor.store_type!='finished': raise ValidationError('Only an active finished-goods store officer can send goods.')
    recipient=User.objects.get(pk=recipient.pk)
    if recipient.status!='active' or recipient.role!='sales_manager':raise ValidationError('Select an active sales manager.')
    size=weight(pack_size_kg);packs=count(packs)
    if material not in VALID_MATERIALS or size is None or size>Decimal('999999.99'):raise ValidationError('Select a valid product and size.')
    if date>timezone.localdate():raise ValidationError('Date cannot be in the future.')
    stock=FinishedStoreStock.objects.select_for_update().filter(material=material,pack_size_kg=size).first()
    from django.db.models import Sum as _Sum
    _queued=SalesGoodsHandover.objects.filter(material=material,pack_size_kg=size,status='pending').aggregate(n=_Sum('packs'))['n'] or 0
    if stock is None or packs>stock.packs-_queued:raise ValidationError('Not enough recorded packs in the store.')
    if FinishedStockEvent.objects.filter(material=material,pack_size_kg=size,kind='received',occurred_on__gt=date).exists() or SalesGoodsHandover.objects.filter(material=material,pack_size_kg=size,date__gt=date).exists():raise ValidationError('Date cannot be before a later stock movement.')
    # Owner 2026-12-26: packs stay in the finished store until the
    # receiver accepts; send only queues the handover.
    obj=SalesGoodsHandover.objects.create(request_key=key,date=date,material=material,pack_size_kg=size,packs=packs,sent_by=actor,recipient=recipient)
    SalesGoodsEvent.objects.create(handover=obj,kind='sent',recorded_by=actor)
    _notify('handover_waiting',actor=actor,sender=actor,receiver=recipient,
            reference=f'bag_stock:sales_goods_handover:{obj.pk}',dedupe_suffix='waiting',
            payload={'material':material,'packs':packs,'pack_size_kg':str(size)})
    return obj

@transaction.atomic
def decide_sales_goods(*,handover_id,actor,accept,reason=''):
    obj=SalesGoodsHandover.objects.select_for_update().get(pk=handover_id)
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or actor.role!='sales_manager' or actor.pk!=obj.recipient_id:raise ValidationError('Only the assigned sales manager can review this handover.')
    if obj.status not in ('pending','partial'):raise ValidationError('This handover has already been reviewed.')
    _guard_dispute(obj)
    if not isinstance(accept,bool):raise ValidationError('Select a decision.')
    if not isinstance(reason,str) or len(reason.strip())>300:raise ValidationError('Enter a valid review reason.')
    if not accept:
        if not reason.strip():raise ValidationError('Enter a reason for rejecting.')
        return _dispute_reject('sales-handovers', obj, actor, reason)
    _remaining_packs=obj.packs-(obj.received_packs or 0)-(obj.shortage_qty or 0)
    store_stock=FinishedStoreStock.objects.select_for_update().filter(material=obj.material,pack_size_kg=obj.pack_size_kg).first()
    if store_stock is None or store_stock.packs<_remaining_packs:raise ValidationError('The finished store does not hold enough recorded packs for this handover. It has not been recorded; ask the MD to check the opening balance.')
    store_stock.packs-=_remaining_packs;store_stock.save(update_fields=['packs'])
    SalesManagerStock.objects.get_or_create(officer=actor,material=obj.material,pack_size_kg=obj.pack_size_kg)
    holding=SalesManagerStock.objects.select_for_update().get(officer=actor,material=obj.material,pack_size_kg=obj.pack_size_kg)
    holding.packs+=_remaining_packs;holding.save(update_fields=['packs'])
    SalesGoodsEvent.objects.get_or_create(handover=obj,kind='received',defaults={'recorded_by':actor})
    obj.received_packs=(obj.received_packs or 0)+_remaining_packs
    obj.status='received'
    obj.reason='';obj.decided_by=actor;obj.decided_at=timezone.now()
    obj.save(update_fields=['status','reason','decided_by','decided_at','received_packs'])
    _notify('handover_accepted',actor=actor,
            sender=obj.sent_by,receiver=actor,
            reference=f'bag_stock:sales_goods_handover:{obj.pk}',dedupe_suffix=obj.status,
            payload={'material':obj.material,'packs':obj.packs,'reason':obj.reason})
    return obj

@transaction.atomic
def return_sales_goods(*,handover_id,actor):
    obj=SalesGoodsHandover.objects.select_for_update().get(pk=handover_id)
    actor=User.objects.get(pk=actor.pk)
    if actor.status!='active' or actor.pk!=obj.sent_by_id or actor.role!='store_officer' or actor.store_type!='finished':raise ValidationError('Only the sender can confirm the return.')
    if obj.status!='disputed':raise ValidationError('This handover is not awaiting return.')
    _guard_dispute(obj)
    # Returned packs never left the store (deducted only on accept).
    SalesGoodsEvent.objects.create(handover=obj,kind='returned',recorded_by=actor)
    obj.status='returned';obj.returned_by=actor;obj.returned_at=timezone.now()
    obj.save(update_fields=['status','returned_by','returned_at'])
    _notify('returns_waiting',actor=actor,sender=obj.sent_by,receiver=obj.recipient,
            reference=f'bag_stock:sales_goods_handover:{obj.pk}',dedupe_suffix='returned',
            payload={'material':obj.material,'packs':obj.packs})
    return obj
