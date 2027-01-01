"""Website parity with the native app custody batch (owner 2026-12-24/25).

Reuses api_v1.custody as the single source of truth: same balances, same
milling/packaging validation, same bran/correction/view-as rules. The web
is a second face on the same records, never a second ledger.
"""
import json
from functools import wraps

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render

from accounts.mixins import (cover_legacy, effective_legacy_roles,
                             forbidden_response, get_current_user)
from accounts.models import User
from api_v1 import custody
from api_v1.auth import role_of
from api_v1.models import BranCollection, RecordCorrection
from audit.utils import log_action
from .website_balances import friendly_code, friendly_reference


def web_user(*roles, store_types=None):
    def decorate(fn):
        @wraps(fn)
        def wrapper(request, *args, **kwargs):
            if not request.session.get('user_id'):
                return redirect('login')
            user = get_current_user(request)
            if not user:
                return forbidden_response(request)
            if roles and not (effective_legacy_roles(user)
                              & set(roles)):
                return forbidden_response(request)
            _cover_role, _cover_store = cover_legacy(user)
            if (store_types and user.role == 'store_officer'
                    and user.store_type not in store_types
                    and not (_cover_role == 'store_officer'
                             and _cover_store in store_types)):
                return forbidden_response(request)
            request.ops_user = user
            return fn(request, *args, **kwargs)
        return wrapper
    return decorate


def _json(resp):
    try:
        return json.loads(resp.content.decode() or '{}')
    except Exception:
        return {}


@web_user()
def balance_history(request):
    """One balance card opened: total at top + tallying history."""
    user = request.ops_user
    staff_id = request.GET.get('staff_id') or ''
    target = user
    if staff_id and str(user.pk) != staff_id:
        if user.role != 'md':
            return forbidden_response(
                request, 'Only the MD can view another staff member.')
        target = get_object_or_404(User, pk=staff_id)
    key = request.GET.get('key', '')
    material = request.GET.get('material') or None
    pack_size = request.GET.get('pack_size_kg') or None
    payload = custody.custody_payload(target)
    balance = None
    for b in payload['balances']:
        if b['key'] != key:
            continue
        if material and b.get('material') != material:
            continue
        if pack_size and str(b.get('pack_size_kg')) not in (
                pack_size, f'{float(pack_size):.2f}'):
            continue
        balance = b
        break
    history = [dict(h, reference=friendly_reference(h.get('reference')))
               for h in payload['history']
               if h.get('balance_key') == key
               and (not material or h.get('material') == material)]
    return render(request, 'operations/parity/balance_history.html', {
        'current_user': user, 'target': target, 'balance': balance,
        'history': history, 'totals': payload['totals'],
        'viewing_other': target.pk != user.pk})


@web_user('store_officer', 'manager', 'md', store_types=('raw',))
def bran_home(request):
    user = request.ops_user
    role = role_of(user)
    if 'manager' in effective_legacy_roles(user) \
            and user.role != 'manager':
        role = 'gm'  # covering GM confirms bran
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'record' and user.role == 'store_officer':
            resp = custody.bran_collections(
                request, {'path': '/api/v1/bran/collections/',
                          'method': 'POST'}, user, role,
                {'material': request.POST.get('material'),
                 'customer_name': request.POST.get('customer_name'),
                 'customer_phone': request.POST.get('customer_phone'),
                 'bags': request.POST.get('bags'),
                 'note': request.POST.get('note', '')}, None)
            body = _json(resp)
            if resp.status_code == 201:
                log_action(request, user, 'operations', 'BRAN_COLLECTION',
                           'Bran collection recorded', 'BranCollection',
                           body.get('data', {}).get('id'))
                messages.success(request, 'Bran collection recorded — '
                                 'waiting for GM confirmation.')
            else:
                messages.error(request, body.get(
                    'message', 'Could not record the collection.'))
            return redirect('operations:bran_home')
        if action == 'shortage_decision':
            # Shortage record, not settle: MD OK, close / Send back.
            from api_v1.handover_ops import shortage_decision
            from api_v1 import enforcement as _E
            try:
                shortage_decision(
                    'bran-collections', request.POST.get('collection_id'),
                    {'decision': request.POST.get('decision', ''),
                     'note': request.POST.get('note', '')}, user, role)
                messages.success(request, 'Shortage record updated.')
            except _E.ApiError as e:
                messages.error(request, e.message)
            return redirect('operations:bran_home')
        if action == 'confirm' and 'manager' in effective_legacy_roles(user):
            pk = request.POST.get('collection_id')
            resp = custody.bran_collections(
                request, {'path': '/api/v1/bran/collections/{id}/confirm/',
                          'method': 'POST'}, user, role,
                {'amount_paid': request.POST.get('amount_paid'),
                 'total_amount': request.POST.get('total_amount'),
                 'payment_status': request.POST.get('payment_status'),
                 'payment_method': request.POST.get('payment_method',
                                                    'cash')}, pk)
            body = _json(resp)
            if resp.status_code == 200:
                log_action(request, user, 'operations', 'BRAN_CONFIRM',
                           'Bran collection confirmed', 'BranCollection', pk)
                msg = 'Bran collection confirmed and saved to bran sales.'
                if body.get('data', {}).get('flagged_for_md'):
                    msg += ' It was above the bran balance — MD alerted.'
                messages.success(request, msg)
            else:
                messages.error(request, body.get(
                    'message', 'Could not confirm the collection.'))
            return redirect('operations:bran_home')
        return forbidden_response(request)
    qs = BranCollection.objects.all()
    if user.role == 'store_officer':
        qs = qs.filter(recorded_by_id=user.pk)
    return render(request, 'operations/parity/bran.html', {
        'current_user': user, 'collections': qs[:50],
        'pending': qs.filter(status='pending_gm'),
        'bran_balance': custody.bran_balance(),
        'custody': custody.custody_payload(user)})


@web_user('md')
def view_as(request, pk):
    """MD read-only view of a staff dashboard. Audited; no acting as them."""
    user = request.ops_user
    target = get_object_or_404(User, pk=pk)
    payload = custody.custody_payload(target)
    custody._audit(user, target, 'view_as')
    log_action(request, user, 'operations', 'VIEW_AS',
               f'Viewed {target.full_name} read-only', 'User', target.pk)
    return render(request, 'operations/parity/view_as.html', {
        'current_user': user, 'target': target, 'custody': payload,
        'activity': [dict(h, reference=friendly_reference(
            h.get('reference'))) for h in payload['history']]})


def _correction_call(request, user, path, method, data, pid=None):
    return custody.corrections(request, {'path': path, 'method': method},
                               user, role_of(user), data, pid)


@web_user()
def corrections_home(request):
    user = request.ops_user
    if request.method == 'POST':
        resp = _correction_call(
            request, user, '/api/v1/record-corrections/', 'POST',
            {'resource': request.POST.get('resource'),
             'record_id': request.POST.get('record_id'),
             'requested_change': request.POST.get('requested_change'),
             'reason': request.POST.get('reason', ''),
             'proposed_fields': (
                 {request.POST['field']: request.POST.get('value', '')}
                 if request.POST.get('field') else {}),
             'discussed_with_receiver': request.POST.get(
                 'discussed_with_receiver') in ('on', 'true', '1')})
        body = _json(resp)
        if resp.status_code == 201:
            messages.success(request, 'Correction request sent to the MD.')
            return redirect('operations:correction_detail',
                            pk=body['data']['id'])
        messages.error(request, body.get(
            'message', 'Could not send the correction request.'))
    qs = RecordCorrection.objects.all()
    if user.role != 'md':
        qs = qs.filter(requested_by_id=user.pk)
    corrections = list(qs[:100])
    for c in corrections:
        c.resource_label = friendly_code(c.resource)
    return render(request, 'operations/parity/corrections.html', {
        'current_user': user, 'corrections': corrections,
        'resources': [(r, friendly_code(r)) for r in
                      sorted(custody.CORRECTION_WHITELIST)],
        'prefill_resource': request.GET.get('resource', ''),
        'prefill_record': request.GET.get('record_id', '')})


@web_user()
def correction_detail(request, pk):
    user = request.ops_user
    c = get_object_or_404(RecordCorrection, pk=pk)
    if user.role != 'md' and c.requested_by_id != user.pk:
        return forbidden_response(request, 'This request is not yours.')
    if request.method == 'POST':
        action = request.POST.get('action')
        if action in ('approve', 'reject'):
            resp = _correction_call(
                request, user, '/api/v1/record-corrections/{id}/decision/',
                'POST', {'decision': action,
                         'note': request.POST.get('note', '')}, pk)
        elif action == 'apply':
            field = (request.POST.get('field') or '').strip()
            resp = _correction_call(
                request, user, '/api/v1/record-corrections/{id}/apply/',
                'PATCH', {'fields': {field: request.POST.get('value', '')}},
                pk)
        else:
            return forbidden_response(request)
        body = _json(resp)
        if resp.status_code in (200, 201):
            messages.success(request, 'Correction updated.')
        else:
            messages.error(request, body.get(
                'message', 'Could not update the correction.'))
        return redirect('operations:correction_detail', pk=pk)
    c.refresh_from_db()
    _label, allowed = custody.CORRECTION_WHITELIST.get(c.resource, (None, ()))
    def plain(v):
        if isinstance(v, dict):
            return ', '.join(f'{friendly_code(k)}: {plain(x)}'
                             for k, x in v.items())
        if isinstance(v, (list, tuple)):
            return ', '.join(plain(x) for x in v)
        return '' if v is None else str(v)
    keys = list((c.old_values or {}).keys()) + [
        k for k in (c.new_values or {}) if k not in (c.old_values or {})]
    change_rows = [{'field': friendly_code(k),
                    'old': plain((c.old_values or {}).get(k)),
                    'new': plain((c.new_values or {}).get(k))}
                   for k in keys]
    return render(request, 'operations/parity/correction_detail.html', {
        'current_user': user, 'c': c,
        'resource_label': friendly_code(c.resource),
        'change_rows': change_rows,
        'allowed_fields': [(f, friendly_code(f)) for f in allowed],
        'requester': User.objects.filter(pk=c.requested_by_id).first()})
