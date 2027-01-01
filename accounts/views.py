from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from accounts.models import User, LoginAttempt
from datetime import timedelta
from django.utils import timezone
from accounts.mixins import get_current_user, role_required
from audit.utils import log_action
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.middleware.csrf import rotate_token
from django.views.decorators.http import require_POST
from accounts.session_security import session_fingerprint


import logging
_log=logging.getLogger(__name__)
def _notify(event,**kw):
    """Fire a notification; never fail the business action (log + swallow)."""
    try:
        from api_v1.notifications import notify_event
        with transaction.atomic():
            return notify_event(event,**kw)
    except Exception:
        _log.exception("notification failed: %s",event)
        return None

def _deactivate_devices(user_id):
    try:
        from api_v1.notifications import deactivate_user_devices
        with transaction.atomic():
            return deactivate_user_devices(user_id)
    except Exception:
        _log.exception("device deactivation failed for user %s",user_id)
        return None

def _staff_changed(actor,staff,action,reference=None,extra_payload=None):
    _notify('staff_changed',actor=actor,sender=actor,receiver=staff,
            extra_users=(staff,) if staff is not None else (),extra_roles=('md',),
            reference=reference or f'accounts:staff:{staff.pk if staff else "deleted"}',
            dedupe_suffix=f'{action}:{timezone.now().isoformat()}',
            payload={'action':action,**(extra_payload or {})})

def _security_alert(actor,staff,action,reference):
    _notify('security_alert',actor=actor,sender=actor,receiver=staff,extra_roles=('md',),
            reference=reference,dedupe_suffix=f'{action}:{timezone.now().isoformat()}',
            payload={'action':action})

def _login_lockout_alert(username):
    day=timezone.localdate().isoformat()
    _notify('security_alert',actor=None,sender=None,receiver=None,extra_roles=('md',),
            reference=f'accounts:login_lockout:{username}:{day}',
            dedupe_suffix=f'{username}:{day}',
            payload={'action':'login_lockout','username':username,'date':day})

def password_problem(password, user):
    if len(password or '') < 10:
        return 'Password must be at least 10 characters.'
    if (password or '').isdigit():
        return 'Password cannot be only numbers.'
    if user is not None and getattr(user, 'username', '') and user.username.lower() in password.lower():
        return 'Password cannot contain the username.'
    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        return " ".join(exc.messages)
    return None

def _client_ip(request):
    return (request.META.get('HTTP_X_FORWARDED_FOR','').split(',')[0].strip() or request.META.get('REMOTE_ADDR',''))[:64]

def _login_locked(username, ip):
    since = timezone.now() - timedelta(minutes=15)
    return LoginAttempt.objects.filter(username=username, ip_address=ip, success=False, created_at__gte=since).count() >= 5




def login_view(request):
    if request.session.get('user_id'):
        return redirect('dashboard')

    error = None
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        ip = _client_ip(request)
        if _login_locked(username, ip):
            _login_lockout_alert(username)
            error = 'Invalid username or password.'
            return render(request, 'accounts/login.html', {'error': error})
        try:
            user = User.objects.get(username=username, status='active')
            if user.can_login and user.check_password(password):
                # Upgrade the legacy unsalted hash after a successful login.
                import re
                if re.fullmatch(r'[0-9a-f]{64}', user.password_hash or ''):
                    user.set_password(password)
                    user.save(update_fields=['password_hash'])
                request.session.flush()
                rotate_token(request)
                request.session['password_fingerprint'] = session_fingerprint(user)
                request.session['user_id'] = user.pk
                request.session['user_role'] = user.role
                request.session['user_name'] = user.full_name
                request.session['store_type'] = user.store_type or ''
                # Store actual identities for Impersonation engine
                request.session['actual_user_id'] = user.pk
                request.session['actual_user_role'] = user.role
                LoginAttempt.objects.create(username=username, ip_address=ip, success=True)
                LoginAttempt.objects.filter(username=username, ip_address=ip, success=False).delete()
                log_action(request, user, 'accounts', 'LOGIN', f'User {username} logged in')
                if user.must_change_password:
                    return redirect('accounts:change_password')
                return redirect('dashboard')
            else:
                LoginAttempt.objects.create(username=username, ip_address=ip, success=False)
                if _login_locked(username, ip):
                    _login_lockout_alert(username)
                error = 'Invalid username or password.'
        except User.DoesNotExist:
            LoginAttempt.objects.create(username=username, ip_address=ip, success=False)
            if _login_locked(username, ip):
                _login_lockout_alert(username)
            error = 'Invalid username or password.'

    return render(request, 'accounts/login.html', {'error': error})


@require_POST
def logout_view(request):
    user = get_current_user(request)
    if user:
        _deactivate_devices(user.pk)
        log_action(request, user, 'accounts', 'LOGOUT', f'User {user.username} logged out')
    request.session.flush()
    return redirect('login')


def dashboard_redirect(request):
    if not request.session.get('user_id'):
        return redirect('login')

    user = get_current_user(request)
    if not user:
        request.session.flush()
        return redirect('login')
    role = user.role
    store_type = user.store_type or ''
    request.session['user_role'] = role
    request.session['store_type'] = store_type
    request.session['user_name'] = user.full_name

    if role == 'store_officer':
        if store_type == 'finished':
            return redirect('operations:finished_home')
        else:
            return redirect('operations:home')

    role_dashboards = {
        'production_officer': '/work/',
        'sales_manager': '/work/sales-goods/',
        'manager': '/reports/dashboard/',
        'md': '/reports/dashboard/',
    }
    return redirect(role_dashboards.get(role, '/'))


# ==========================================
# STAFF MANAGEMENT VIEWS (MD ONLY)
# ==========================================

@role_required('md')
def staff_list(request):
    """Staff list + Temporary cover (MD only).

    Cover may be assigned for any role except MD, including a
    vacant role with no holder, to any other existing active
    staff member (Sarah 2027-01-01). Same server function as
    the app API, so duties/balances/attribution match."""
    user = get_current_user(request)
    if request.method == 'POST':
        from api_v1.role_management import end_cover, start_cover
        action = request.POST.get('action')
        if action == 'assign_cover':
            data = {
                'role': request.POST.get('cover_role'),
                'cover_staff_id': request.POST.get('cover_staff_id'),
                'until': request.POST.get('cover_until') or None,
                'reason': request.POST.get('cover_reason') or '',
            }
            resp = start_cover(data, user)
            if resp.status_code == 201:
                messages.success(request, 'Temporary cover assigned.')
            else:
                import json as _json
                try:
                    _body = _json.loads(resp.content)
                    messages.error(request, _body.get(
                        'message', 'Could not assign cover.'))
                except Exception:
                    messages.error(request, 'Could not assign cover.')
            return redirect('accounts:staff_list')
        if action == 'end_cover':
            resp = end_cover(request.POST.get('assignment_id'), user)
            if resp.status_code == 200:
                messages.success(request, 'Temporary cover ended.')
            else:
                messages.error(request, 'Could not end cover.')
            return redirect('accounts:staff_list')
    staff = User.objects.exclude(status='dismissed').order_by('status', 'full_name')
    from api_v1.models import RoleAssignment
    from api_v1.role_management import ROLE_TITLES, roles_payload
    active_covers = []
    for row in RoleAssignment.objects.filter(
            is_current=True, is_cover=True).order_by('role'):
        cover_user = User.objects.filter(pk=row.user_id).first()
        holder = User.objects.filter(
            pk=row.covers_user_id).first() if row.covers_user_id else None
        active_covers.append({
            'id': row.pk, 'role': row.role,
            'role_title': ROLE_TITLES.get(row.role, row.role),
            'cover_name': cover_user.full_name if cover_user else '',
            'holder_name': holder.full_name if holder else '',
            'vacant': holder is None,
            'until': row.cover_until,
        })
    cover_staff = [u for u in staff
                   if u.status == 'active' and u.role != 'md']
    return render(request, 'accounts/staff_list.html', {
        'current_user': user, 'staff': staff,
        'cover_roles': roles_payload(),
        'cover_staff': cover_staff,
        'active_covers': active_covers,
    })


def _role_changed(staff, role, store_type):
    try:
        from api_v1.role_management import normalize_role, holder_role
        return normalize_role(role, store_type) != holder_role(staff)
    except Exception:
        return False


def _role_occupied(role, store_type):
    try:
        from api_v1.role_management import (normalize_role, current_holder,
                                            sync_existing_assignments)
        api_role = normalize_role(role, store_type)
        if not api_role:
            return False
        sync_existing_assignments()
        holder, conflicts = current_holder(api_role)
        return bool(holder or conflicts)
    except Exception:
        return False


# Permanent single-holder roles offered on the web. The MD role is never
# offered when adding staff, and the store is derived from the role
# (Procurement = raw store, Finished Goods = finished store) instead of
# a separate store selector.
_WEB_ROLES = [
    ('raw_store', 'Procurement Officer', 'store_officer', 'raw'),
    ('production', 'Production Officer', 'production_officer', None),
    ('finished_store', 'Finished Goods Store Officer', 'store_officer', 'finished'),
    ('sales_manager', 'Sales Manager', 'sales_manager', None),
    ('gm', 'General Manager (GM)', 'manager', None),
]


def _parse_web_role(value, store_type=''):
    """Return (legacy_role, store_type, permanent_code) or None.

    Accepts the permanent-role codes used by the form, plus the legacy
    role/store pair so older posts still derive the same assignment.
    'md' is never accepted here.
    """
    value = (value or '').strip()
    if value.lower().replace('-', '_').replace(' ', '_') in (
            '', 'unassigned', 'none', 'no_role', 'select'):
        return ('unassigned', None, None)
    if value.lower().replace(' ', '_') == 'store_officer' \
            and store_type not in ('raw', 'finished'):
        return None
    # Exact role names and codes alike (Sarah 2027-01-01).
    try:
        from api_v1.role_management import normalize_role
        code = normalize_role(value, store_type or None)
    except Exception:
        code = None
    if code == 'md':
        return None
    for _code, _label, legacy, store in _WEB_ROLES:
        if code == _code:
            return (legacy, store, _code)
    for code, _label, legacy, store in _WEB_ROLES:
        if value == code:
            return (legacy, store, code)
    if value == 'store_officer' and store_type in ('raw', 'finished'):
        code = 'raw_store' if store_type == 'raw' else 'finished_store'
        return ('store_officer', store_type, code)
    for code, _label, legacy, store in _WEB_ROLES:
        if value == legacy and store is None:
            return (legacy, None, code)
    return None


def _vacant_role_options(current_staff=None):
    """Vacant permanent roles only (never MD).

    When every permanent role has a holder, the only option is staff
    with no role ('unassigned'). For editing, the staff member's own
    current role stays selectable so their name can be saved.
    """
    current_code = None
    if current_staff is not None:
        try:
            from api_v1.role_management import holder_role
            current_code = holder_role(current_staff)
        except Exception:
            current_code = None
        if current_code == 'md':
            return [('md', 'Managing Director (MD)')]
    options = []
    for code, label, legacy, store in _WEB_ROLES:
        if code == current_code or not _role_occupied(legacy, store):
            options.append((code, label))
    # No role is always a choice when adding staff or editing
    # unassigned staff (Sarah 2027-01-01), vacant roles or not.
    if current_staff is None or current_code is None:
        options.append(('unassigned', 'No role (unassigned)'))
    return options


def _current_role_value(staff):
    try:
        from api_v1.role_management import holder_role
        code = holder_role(staff)
    except Exception:
        code = None
    if code:
        return code
    parsed = _parse_web_role(staff.role, staff.store_type or '')
    return parsed[2] if parsed and parsed[2] else staff.role

@role_required('md')
def staff_register(request):
    user = get_current_user(request)
    error = None

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        username = request.POST.get('username', '').strip().lower()
        parsed_role = _parse_web_role(request.POST.get('role', ''),
                                      request.POST.get('store_type', ''))
        role, store_type = parsed_role[:2] if parsed_role else ('', '')
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not full_name or not username or not role or not password:
            error = "Please fill in all required fields."
        elif password != confirm_password:
            error = "Passwords do not match."
        elif not parsed_role:
            error = "Select a vacant permanent role or No role."
        elif len(full_name)>200 or len(username)>150:
            error = "Name or username is too long."
        elif User.objects.filter(username=username).exists():
            error = f"Username '{username}' is already taken."
        elif _role_occupied(role, store_type):
            error = "This permanent role already has a holder. Use a counted role change."
        else:
            sales_user_type = None

            new_staff = User(
                username=username,
                full_name=full_name,
                role=role,
                store_type=store_type,
                sales_user_type=sales_user_type,
                created_by=user,
                status='active',
                # MD-created temporary password: force-show the change
                # page on first login; staff may keep it (skip) instead.
                must_change_password=True,
            )
            error = password_problem(password, new_staff)
            if not error:
                with transaction.atomic():
                    new_staff.set_password(password)
                    new_staff.save()
                    from api_v1.role_management import normalize_role, _start_assignment
                    _api_role = normalize_role(role, store_type)
                    if _api_role:
                        _start_assignment(_api_role, new_staff, user,
                                          "Assigned on staff creation")
                    log_action(request, user, 'accounts', 'REGISTER_STAFF', f'Registered new staff: {username} ({role})')
                _staff_changed(user,new_staff,'registered',extra_payload={'role':role,'username':username})
                messages.success(request, f"Staff '{full_name}' registered successfully.")
                return redirect('accounts:staff_list')

    return render(request, 'accounts/staff_register.html', {
        'current_user': user,
        'error': error,
        'roles': _vacant_role_options(),
    })


@role_required('md')
def staff_edit(request, pk):
    user = get_current_user(request)
    staff = get_object_or_404(User, pk=pk)
    error = None

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        posted_role = request.POST.get('role', '')
        if posted_role == 'md' and staff.role == 'md':
            parsed_role = ('md', None, 'md')
        else:
            parsed_role = _parse_web_role(
                posted_role, request.POST.get('store_type', ''))
        role, store_type = parsed_role[:2] if parsed_role else ('', '')
        notes = request.POST.get('notes', '').strip()

        # MD assigns a vacant role to unassigned staff directly,
        # no count-to-GM step (Sarah 2027-01-01). A holder moving
        # or losing a role stays on the counted swap/removal path.
        _new_code = parsed_role[2] if parsed_role else None
        try:
            from api_v1.role_management import holder_role as _held
            _current_code = _held(staff)
        except Exception:
            _current_code = None
        _direct_assign = bool(
            _new_code and _new_code != 'md'
            and _current_code is None)
        if not full_name or not role:
            error = "Full Name and Role are required."
        elif not parsed_role:
            error = "Select a valid role."
        elif len(full_name)>200:
            error = "Name is too long."
        elif staff.is_last_active_md and role != 'md':
            error = "This is the last active MD account. Create another MD first."
        elif _direct_assign and _role_occupied(role, store_type):
            error = "This permanent role already has a holder. Only vacant roles can be assigned directly."
        elif _role_changed(staff, role, store_type) \
                and not _direct_assign:
            error = "Use a counted role change to change this staff member's role."
        else:
            old_role = staff.role
            staff.full_name = full_name
            staff.role = role
            staff.store_type = store_type if role == 'store_officer' else None
            staff.sales_user_type = None
            staff.notes = notes
            staff.save()
            if _direct_assign:
                from api_v1.role_management import _start_assignment
                _start_assignment(_new_code, staff, user,
                                  "Assigned directly by MD")

            log_msg = f'Updated staff profile for {staff.username}'
            if old_role != role:
                log_msg += f' (Role changed from {old_role} to {role})'
            log_action(request, user, 'accounts', 'EDIT_STAFF', log_msg)
            _staff_changed(user,staff,'edited',extra_payload={'role':role,'username':staff.username})
            
            messages.success(request, f"Profile for '{full_name}' updated.")
            return redirect('accounts:staff_list')

    return render(request, 'accounts/staff_edit.html', {
        'current_user': user,
        'staff': staff,
        'error': error,
        'roles': _vacant_role_options(staff),
        'current_role': _current_role_value(staff),
    })

# ==========================================
# IMPERSONATION VIEWS (MD ONLY)
# ==========================================

@role_required('md')
def md_impersonate(request, target_id):
    from django.http import HttpResponseForbidden
    return HttpResponseForbidden('Impersonation is unavailable.')


def md_stop_impersonating(request):
    from django.http import HttpResponseForbidden
    return HttpResponseForbidden('Impersonation is unavailable.')



@role_required('md')
def staff_reset_password(request, pk):
    user = get_current_user(request)
    staff = get_object_or_404(User, pk=pk)
    error = None

    if request.method == 'POST':
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not password:
            error = "Password cannot be empty."
        elif password != confirm_password:
            error = "Passwords do not match."
        else:
            error = password_problem(password, staff)
            if not error:
                with transaction.atomic():
                    staff.set_password(password)
                    staff.must_change_password=True
                    staff.save(update_fields=['password_hash','must_change_password'])
                    LoginAttempt.objects.filter(username=staff.username).delete()
                    log_action(request, user, 'accounts', 'RESET_PASSWORD', f'Reset password for user: {staff.username}')
                _staff_changed(user,staff,'password_reset',
                               extra_payload={'username':staff.username,'must_change_password':True})
                _security_alert(user,staff,'password_reset',f'accounts:staff:{staff.pk}')
                messages.success(request, f"Password reset for '{staff.full_name}'.")
                return redirect('accounts:staff_list')

    return render(request, 'accounts/staff_reset_password.html', {
        'current_user': user, 'staff': staff, 'error': error
    })


@role_required('md')
def staff_action(request, pk):
    user = get_current_user(request)
    staff = get_object_or_404(User, pk=pk)

    if request.method == 'POST':
        action = request.POST.get('action')
        notes = request.POST.get('notes', '').strip()

        if action in ['suspend', 'dismiss', 'reactivate']:
            old_status = staff.status
            if action == 'suspend':
                staff.status = 'suspended'
            elif action == 'dismiss':
                staff.status = 'dismissed'
            elif action == 'reactivate':
                staff.status = 'active'
            
            if notes:
                staff.notes = f"[{action.upper()}]: {notes}\n" + staff.notes

            if staff.pk == user.pk:
                messages.error(request, "You cannot suspend or dismiss yourself.")
                return redirect('accounts:staff_list')
            if action == 'dismiss' and _role_changed(staff, staff.role, staff.store_type) is False and staff.role != 'unassigned':
                messages.error(request, "Remove a role holder through a counted role change.")
                return redirect('accounts:staff_list')
            if action in ('suspend', 'dismiss') and staff.is_last_active_md:
                messages.error(request, "This is the last active MD account. Create another MD first.")
                return redirect('accounts:staff_list')

            staff.save()
            if action in ('suspend','dismiss'):
                _deactivate_devices(staff.pk)
            log_action(request, user, 'accounts', f'STAFF_{action.upper()}', f'{action.title()} user: {staff.username}')
            _staff_changed(user,staff,action,extra_payload={'username':staff.username,'status':staff.status})
            if action in ('suspend','dismiss'):
                _security_alert(user,staff,action,f'accounts:staff:{staff.pk}')
            messages.success(request, f"Staff '{staff.full_name}' is now {staff.get_status_display().lower()}.")
    
    return redirect('accounts:staff_list')


@role_required('md')
def staff_delete(request, pk):
    from django.apps import apps
    from django.http import HttpResponseForbidden
    user=get_current_user(request); staff=get_object_or_404(User,pk=pk)
    if staff.pk==user.pk: return HttpResponseForbidden('You cannot delete yourself.')
    if staff.is_last_active_md: return HttpResponseForbidden('This is the last active MD account. Create another MD first.')
    if staff.role != 'unassigned': return HttpResponseForbidden('Remove a role holder through a counted role change; records remain.')
    if request.method!='POST': return HttpResponseForbidden('Delete requires POST confirmation.')
    total=0
    for model in apps.get_models():
        for f in model._meta.fields:
            if f.is_relation and f.related_model is User and model is not User:
                total+=model.objects.filter(**{f.name:staff}).count()
    if total:
        return HttpResponseForbidden(f'Cannot delete: {total} linked records. Dismiss or suspend instead.')
    name=staff.full_name; deleted_pk=staff.pk; deleted_username=staff.username; staff.delete()
    _notify('staff_changed',actor=user,sender=user,receiver=None,extra_roles=('md',),
            reference=f'accounts:staff:{deleted_pk}',dedupe_suffix='deleted',
            payload={'action':'deleted','username':deleted_username})
    log_action(request,user,'accounts','STAFF_DELETED',f'Deleted zero-record staff account: {name}')
    messages.success(request,'Staff account deleted.')
    return redirect('accounts:staff_list')

def change_password_view(request):
    user = get_current_user(request)
    if not user:
        return redirect('login')
    error = None
    if request.method == 'POST' and request.POST.get('action') == 'skip':
        # Staff chose to keep the MD-set password. Clear the forced
        # prompt; they can still change it later from this page.
        if user.must_change_password:
            user.must_change_password = False
            user.save(update_fields=['must_change_password'])
            log_action(request, user, 'accounts', 'PASSWORD_CHANGE_SKIPPED',
                       f'User {user.username} kept the MD-set password')
        messages.success(request, 'Password kept. You can change it any time.')
        return redirect('dashboard')
    if request.method == 'POST':
        password = request.POST.get('password', '')
        confirm = request.POST.get('confirm_password', '')
        current = request.POST.get('current_password', '')
        if not user.check_password(current):
            error = 'Current password is incorrect.'
        elif password != confirm:
            error = 'Passwords do not match.'
        else:
            error = password_problem(password, user)
            if not error:
                with transaction.atomic():
                    user.set_password(password)
                    user.must_change_password = False
                    user.save(update_fields=['password_hash', 'must_change_password'])
                    log_action(request, user, 'accounts', 'CHANGE_PASSWORD', f'User {user.username} changed password')
                request.session.flush()
                messages.success(request, 'Password changed. Please log in again.')
                return redirect('login')
    return render(request, 'accounts/change_password.html', {'current_user': user, 'error': error, 'must_change': user.must_change_password})
