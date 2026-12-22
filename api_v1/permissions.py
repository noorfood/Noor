"""Role permission helpers (brief 10.3). Six API roles only; cleaners, team
members, transporters and receivers are records, never users."""
from .auth import ROLES, role_of  # noqa
from .registry import ENDPOINTS

def allowed_roles(method, path):
    for ep in ENDPOINTS:
        if ep["method"] == method and ep["path"] == path:
            return ep["roles"]
    return []

def can(role, method, path):
    roles = allowed_roles(method, path)
    if not roles:
        return True
    if role in roles:
        return True
    return method == "GET" and role in ("md", "gm")  # oversight reads; MD never submits operational records
