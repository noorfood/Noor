from decimal import Decimal
from django.core.exceptions import ValidationError
from .models import MasterRecord, norm_phone

def find_by_phone(kind, phone):
    n = norm_phone(phone)
    return MasterRecord.objects.filter(kind=kind, phone_normalised=n, status='active').first() if n else None

def create_with_duplicate_check(kind, name, phone='', actor=None, **kw):
    """Add a name, only by its owning role (see MasterRecord.OWNING_ROLES).

    actor=None is for internal/legacy callers that have already done
    their own role check; the web view always passes the actor.
    """
    kind = (kind or '').strip().lower()
    if kind in MasterRecord.RETIRED_KINDS:
        raise ValidationError(f'{kind.title()} names are no longer added here.')
    if kind not in dict(MasterRecord.KINDS):
        raise ValidationError('Choose a valid type of name to add.')
    if actor is not None and not MasterRecord.can_add(kind, actor):
        raise ValidationError('Your role does not add this type of name.')
    if not (name or '').strip():
        raise ValidationError('Enter the name.')
    existing = find_by_phone(kind, phone)
    if existing:
        return existing, False
    return MasterRecord.objects.create(kind=kind, name=name.strip(), phone=(phone or '').strip(), **kw), True


def notify(recipient, event, title, body='', ref=''):
    from .models import Notification
    return Notification.objects.create(recipient=recipient, event=event, title=title, body=body, ref=ref)
