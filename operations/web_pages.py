"""Website parity pages (2026-12-30): the app screens the website was
missing — Financial Performance, Records History, Warehouse accounts,
Labour, Control (with factory reset) and Notifications. Every figure
comes from the same server functions the app API uses, so the website
and the app always show the same numbers."""
import csv
import io
import json
from decimal import Decimal

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import redirect, render

from accounts.mixins import get_current_user, role_required


def _ctx(request, **extra):
    extra['current_user'] = get_current_user(request)
    return extra


@role_required('md')
def financial_performance(request):
    from api_v1.changes_20261230 import financial_performance as fp
    month = request.GET.get('month') or 'current'
    if month not in ('current', 'last', 'all') and len(month) != 7:
        month = 'current'
    data = fp(month)
    # Sarah 2026-12-31: expenses, commission and bonus separate;
    # owed split Sales Managers / Warehouses / GM; chart colours
    # Sales Managers yellow, bran red, warehouses deep blue.
    # All figures are the API payload's own fields; for All time the
    # per-month rows carry the same fields and are summed here.
    def dec(v):
        try:
            return Decimal(str(v))
        except Exception:
            return Decimal('0')
    rows = data.get('months') or [data]
    def total(field):
        return sum((dec(r.get(field)) for r in rows), Decimal('0'))
    def nested_total(section, field):
        return sum((dec((r.get(section) or {}).get(field))
                    for r in rows), Decimal('0'))
    revenue = {k: nested_total('revenue', k) for k in
               ('direct', 'sales_managers', 'warehouse', 'bran')}
    revenue_total = sum(revenue.values(), Decimal('0'))
    chart = []
    for key, label, colour in (
            ('sales_managers', 'Sales Managers', '#E8B400'),
            ('warehouse', 'Warehouses', '#0B3D91'),
            ('bran', 'Bran', '#C0392B'),
            ('direct', 'Direct sales (GM)', '#1E7A4C')):
        amount = revenue[key]
        pct = (amount * 100 / revenue_total) if revenue_total else Decimal('0')
        chart.append({'key': key, 'label': label, 'colour': colour,
                      'amount': amount, 'pct': round(float(pct), 1)})
    # Owed components (2026-12-31): SM sold-not-sent + unsold
    # packs / Warehouses unpaid packs at MD price / GM direct +
    # manager + bran money not yet sent to MD; sent-unconfirmed
    # GM money is Pending,
    # separate. Owed is a position (live, or month-end), never
    # summed across months.
    _owed_src = data.get('owed_by_source') or {}
    _owed_full = data.get('owed_to_company') or {}
    owed = {
        'sales_managers': dec(_owed_src.get('sales_managers')),
        'sm_sold_not_sent': dec(
            _owed_full.get('sm_sold_money_not_sent_to_gm')),
        'sm_unsold_value': dec(_owed_full.get('sm_unsold_packs_value')),
        'warehouses': dec(_owed_src.get('warehouses')),
        'general_manager': dec(_owed_src.get('general_manager')),
        'direct_not_yet_sent': dec(
            _owed_full.get('direct_not_yet_sent_to_md')),
        'manager_not_yet_sent': dec(
            _owed_full.get('manager_not_yet_sent_to_md')),
        'bran_not_yet_sent': dec(
            _owed_full.get('bran_not_yet_sent_to_md')),
        'gm_to_md_pending': dec(_owed_full.get('gm_to_md_pending')),
    }
    owed['total'] = (owed['sales_managers'] + owed['warehouses']
                     + owed['general_manager'])
    split = {
        'expenses': total('expenses'),
        'commission': total('commission'),
        'bonus': total('bonus'),
    }
    split['total'] = split['expenses'] + split['commission'] + split['bonus']
    return render(request, 'operations/parity/financial_performance.html',
                  _ctx(request, data=data, month=month, chart=chart,
                       owed=owed, split=split))


@role_required('md')
def records_history(request):
    from api_v1.changes_20261230 import current_month, parse_month
    from api_v1.contract_b import _history_rows
    month = request.GET.get('month') or current_month()
    if not parse_month(month):
        month = current_month()
    search = request.GET.get('search') or ''
    rows = _history_rows(month, search)
    from .website_balances import friendly_code, friendly_reference
    rows = [dict(r, reference=friendly_reference(r.get('reference')),
                 material=friendly_code(r.get('material')),
                 status=friendly_code(r.get('status'))) for r in rows]
    fmt = (request.GET.get('format') or '').lower()
    if fmt == 'csv':
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(['Date', 'Receipt', 'Who', 'Action', 'To',
                         'Material', 'Qty', 'Amount (NGN)', 'Status'])
        for r in rows:
            writer.writerow([r['date'], r['reference'], r['who'], r['what'],
                             r['whom'], r['material'], r['quantity'],
                             r['amount'], r['status']])
        resp = HttpResponse('﻿' + buf.getvalue(),
                            content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = \
            f'attachment; filename="noor-records-{month}.csv"'
        return resp
    page = Paginator(rows, 20).get_page(request.GET.get('page'))
    return render(request, 'operations/parity/records_history.html',
                  _ctx(request, page=page, month=month, search=search,
                       total=len(rows)))


@role_required('md', 'manager')
def warehouse_accounts(request):
    from api_v1.changes_20261230 import warehouse_prices
    from api_v1.contract_b import warehouse_account_rows
    rows = warehouse_account_rows()
    total_owe = sum((Decimal(str(r['owe'])) for r in rows), Decimal('0'))
    return render(request, 'operations/parity/warehouse_accounts.html',
                  _ctx(request, rows=rows, total_owe=total_owe,
                       prices=warehouse_prices()))


@role_required('md', 'manager')
def warehouse_detail(request, key):
    from api_v1.contract_b import warehouse_account_rows
    row = next((r for r in warehouse_account_rows()
                if r['warehouse_key'] == key), None)
    if row is None:
        messages.error(request, 'That warehouse was not found.')
        return redirect('operations:warehouse_accounts')
    return render(request, 'operations/parity/warehouse_detail.html',
                  _ctx(request, row=row))


@role_required('md', 'manager')
def warehouse_record_result(request, key=None):
    """Record result. From a warehouse detail page the warehouse is
    locked to the one clicked; from the GM menu it is selected."""
    from api_v1.contract_b import warehouse_account_rows, warehouse_results
    user = get_current_user(request)
    rows = warehouse_account_rows()
    locked = None
    if key:
        locked = next((r for r in rows if r['warehouse_key'] == key), None)
        if locked is None:
            messages.error(request, 'That warehouse was not found.')
            return redirect('operations:warehouse_accounts')
    error = None
    if request.method == 'POST':
        data = {k: v for k, v in request.POST.items()}
        if locked:
            data['warehouse_name'] = locked['warehouse_name']
            if locked.get('warehouse_id'):
                data['warehouse_id'] = locked['warehouse_id']
        role = 'md' if user.role == 'md' else 'gm'
        resp = warehouse_results(
            request, {'method': 'POST', 'path': '/warehouse-results/'},
            user, role, {}, data)
        if resp.status_code in (200, 201):
            messages.success(request, 'Warehouse result recorded.')
            if locked:
                return redirect('operations:warehouse_detail', key=key)
            return redirect('operations:warehouse_accounts')
        try:
            _body = json.loads(resp.content)
            error = _body.get('message') or _body.get(
                'error', {}).get('message', 'Check the fields.')
            _fields = _body.get('fields') or {}
            _detail = ' '.join(
                str(v[0]) for v in _fields.values() if v)
            if _detail and _detail not in error:
                error = f'{error} {_detail}'
        except Exception:
            error = 'Check the fields.'
    return render(request, 'operations/parity/warehouse_result_form.html',
                  _ctx(request, rows=rows, locked=locked, error=error,
                       posted=request.POST))


@role_required('md')
def labour(request):
    from api_v1.contract_b import labour as labour_api, labour_payload
    user = get_current_user(request)
    error = None
    if request.method == 'POST':
        # Sarah 2026-12-31: labour has no payment / paid / remaining
        # on the website — rates and the accrued total only.
        if request.POST.get('action') != 'rates':
            messages.error(request, 'Labour payments are not recorded '
                                    'here. Set the labour rates only.')
            return redirect('operations:labour')
        path = '/labour/rates/'
        data = {k: v for k, v in request.POST.items() if v != ''}
        resp = labour_api(request, {'method': 'POST', 'path': path},
                          user, 'md', {}, data)
        if resp.status_code in (200, 201):
            messages.success(request, 'Saved.')
            return redirect('operations:labour')
        try:
            error = json.loads(resp.content).get('error', {}).get(
                'message', 'Check the fields.')
        except Exception:
            error = 'Check the fields.'
    return render(request, 'operations/parity/labour.html',
                  _ctx(request, data=labour_payload(), error=error))


@role_required('md')
def control(request):
    """Managing Director Control hub — same entries as the app,
    factory reset last with its safeguards (type RESET + MD password).
    The MD also sets his own Call MD phone here (2026-12-30f)."""
    from api_v1.md_phone import clean_phone
    user = get_current_user(request)
    error = None
    error_action = request.POST.get('action') if request.method == 'POST' else None
    if request.method == 'POST' and \
            request.POST.get('action') == 'md_phone':
        if request.session.get('impersonate_id'):
            error = 'Exit view-as first to set your phone number.'
        else:
            cleaned, phone_error = clean_phone(
                request.POST.get('md_phone'))
            if phone_error:
                error = phone_error
            else:
                user.phone = cleaned
                user.save(update_fields=['phone'])
                messages.success(
                    request,
                    'Your phone number is saved. Staff can call you '
                    'from Help.' if cleaned else
                    'Your phone number is cleared.')
                return redirect('operations:control')
    elif request.method == 'POST':
        if request.session.get('impersonate_id'):
            error = 'Factory reset is closed while viewing as staff.'
        elif request.POST.get('confirm') != 'RESET':
            error = 'Type RESET to confirm.'
        elif not user.check_password(request.POST.get('password') or ''):
            error = 'Your password is not correct.'
        else:
            from api_v1.factory_reset import factory_reset
            factory_reset(user)
            messages.success(request, 'Factory reset complete.')
            return redirect('dashboard')
    return render(request, 'operations/parity/control.html',
                  _ctx(request, error=error, error_action=error_action,
                       md_phone=user.phone or '',
                       md_phone_set=bool(user.phone)))


def help_page(request):
    """Help with Call MD (2026-12-30f): tel: link when the MD has
    set his number in Control, a clear not-set note when he has not."""
    user = get_current_user(request)
    if not user:
        return redirect('login')
    from api_v1.md_phone import md_phone_payload
    return render(request, 'operations/parity/help.html',
                  _ctx(request, **md_phone_payload()))


def notifications(request):
    """Read/Unread tap tabs (default Unread) + All/Needs action
    drop-down across both, Read all — same as the app."""
    user = get_current_user(request)
    if not user:
        return redirect('login')
    from api_v1.models import Notification
    from api_v1.notifications import (mark_all_notifications_read,
                                       mark_notification_read,
                                       notification_needs_action)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'read_all':
            mark_all_notifications_read(user.pk)
        elif action == 'read' and request.POST.get('id', '').isdigit():
            n = Notification.objects.filter(
                pk=int(request.POST['id']), user_id=user.pk).first()
            if n:
                mark_notification_read(n)
        return redirect(request.get_full_path())
    tab = request.GET.get('tab') or 'unread'
    show = request.GET.get('show') or 'all'
    qs = Notification.objects.filter(user_id=user.pk)
    unread_count = qs.filter(is_read=False).count()
    items = list(qs[:300])
    for n in items:
        n.needs_action = notification_needs_action(n)
    needs_count = sum(1 for n in items if n.needs_action)
    if tab == 'unread':
        items = [n for n in items if not n.is_read]
    else:
        items = [n for n in items if n.is_read]
    if show == 'needs':
        items = [n for n in items if n.needs_action]
    return render(request, 'operations/parity/notifications.html',
                  _ctx(request, items=items[:100], tab=tab, show=show,
                       unread_count=unread_count, needs_count=needs_count))
