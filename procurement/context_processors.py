from procurement.models import RawMaterialReceipt

def pending_actions(request):
    """
    Context processor to provide global counts of pending actions for MD/Managers.
    Works with the system's session-based role system.
    """
    context = {
        'global_pending_raw_costs': 0,
        'cover': None,
    }
    # Temporary-cover marker data for every website page (the
    # banner itself is hidden on Notifications -- Sarah crossed
    # the Temporary Cover card out there).
    try:
        user_id = request.session.get('user_id')
        if user_id and not request.session.get('impersonate_id'):
            from accounts.models import User
            from api_v1.role_management import cover_context
            _user = User.objects.filter(
                pk=user_id, status='active').first()
            if _user is not None:
                context['cover'] = cover_context(_user)
    except Exception:
        context['cover'] = None
    
    user_role = request.session.get('user_role')
    
    if user_role == 'md':
        context['global_pending_raw_costs'] = RawMaterialReceipt.objects.filter(cost_status='pending').count()
        
    return context
