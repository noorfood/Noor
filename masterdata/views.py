from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import render, redirect
from accounts.mixins import role_required, get_current_user
from .models import MasterRecord
from .services import create_with_duplicate_check

@role_required('manager', 'md', 'sales_manager', 'store_officer', 'production_officer')
def master_list(request):
    user = get_current_user(request)
    kind = (request.GET.get('kind') or 'customer').strip().lower()
    if kind not in dict(MasterRecord.KINDS):
        kind = 'customer'
    if request.method == 'POST':
        try:
            create_with_duplicate_check(
                kind, request.POST.get('name', ''), request.POST.get('phone', ''),
                actor=user, state=request.POST.get('state', '').strip())
            messages.success(request, 'Name saved.')
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        return redirect(f'/masterdata/?kind={kind}')
    return render(request, 'masterdata/list.html', {
        'current_user': user, 'kind': kind,
        'kind_label': dict(MasterRecord.KINDS).get(kind, kind.title()),
        'can_add': MasterRecord.can_add(kind, user),
        'records': MasterRecord.objects.filter(kind=kind, status='active')})
