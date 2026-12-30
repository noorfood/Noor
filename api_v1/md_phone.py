"""Call MD phone (Sarah 2026-12-30f).

The Managing Director sets his own phone number in Control (app API
or website); it is stored on his staff profile (accounts.User.phone)
and exposed to signed-in staff as md_phone so Help can offer a
tel: call link. Blank means not set yet: callers must show that
gracefully and never invent a number. Only the MD may set his own
number; nobody can set another person's.
"""
import re

from django.apps import apps

_PHONE_OK = re.compile(r"^\+?[0-9\s\-()]+$")


def clean_phone(raw):
    """(cleaned, error) — empty clears the number."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not text:
        return "", None
    digits = re.sub(r"\D", "", text)
    if not _PHONE_OK.match(text) or not (7 <= len(digits) <= 15):
        return None, "Enter a valid phone number, or leave it blank."
    return text[:40], None


def tel_href(phone):
    """tel: link target keeping a leading + and digits only."""
    text = str(phone or "").strip()
    if not text:
        return ""
    digits = re.sub(r"\D", "", text)
    return "tel:" + ("+" if text.startswith("+") else "") + digits


def md_user():
    """The permanent Managing Director holder, else the first active
    MD account (legacy installs without role assignments)."""
    User = apps.get_model("accounts", "User")
    try:
        Assignment = apps.get_model("api_v1", "RoleAssignment")
        row = Assignment.objects.filter(
            role="md", is_current=True, is_cover=False).first()
        if row is not None:
            holder = User.objects.filter(pk=row.user_id).first()
            if holder is not None:
                return holder
    except Exception:
        pass
    return User.objects.filter(role="md", status="active") \
        .order_by("pk").first()


def md_phone_payload():
    """{'md_phone', 'md_name', 'md_phone_set', 'md_tel'} for staff."""
    from .request_cache import memo
    return memo("md_phone_payload", _md_phone_payload)


def _md_phone_payload():
    try:
        md = md_user()
    except Exception:
        md = None
    phone = (getattr(md, "phone", "") or "").strip() if md else ""
    return {
        "md_phone": phone or None,
        "md_name": (getattr(md, "full_name", "") or "") if md else "",
        "md_phone_set": bool(phone),
        "md_tel": tel_href(phone) or None,
    }
