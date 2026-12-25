"""Custom-account session binding; not a replacement for a full security review."""
from django.shortcuts import redirect
from django.utils.crypto import constant_time_compare, salted_hmac
from accounts.models import User

# Paths a must-change-password user may still reach: the change form itself,
# logout, login, static assets, and the JSON API (which has its own auth and
# must not receive an HTML redirect).
_MUST_CHANGE_ALLOWED_PREFIXES = (
    '/staff/change-password/', '/logout/', '/static/', '/api/', '/health/',
)

def session_fingerprint(user):
    return salted_hmac('noor.custom-account.session.v1',user.password_hash).hexdigest()

class PasswordSessionMiddleware:
    def __init__(self,get_response):self.get_response=get_response
    def __call__(self,request):
        pk=request.session.get('actual_user_id') or request.session.get('user_id')
        if pk:
            user=User.objects.filter(pk=pk).only('password_hash','must_change_password').first()
            fingerprint=request.session.get('password_fingerprint','')
            if not user or not isinstance(fingerprint,str) or not constant_time_compare(fingerprint,session_fingerprint(user)):
                request.session.flush()
            elif user.must_change_password and request.path != '/' and not request.path.startswith(_MUST_CHANGE_ALLOWED_PREFIXES):
                # Enforced on every page, not just as a post-login redirect:
                # direct browsing cannot bypass a forced password change.
                return redirect('accounts:change_password')
        return self.get_response(request)
