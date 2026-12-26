"""Role permission helpers (brief 10.3). Six API roles only; cleaners, team
members, transporters and receivers are records, never users.

Fail-closed: an unmatched method+path is denied, never allowed. Public
registry rows are the only unauthenticated allowance. MD/GM oversight reads
(GET) remain allowed on registered endpoints; writes stay role-strict.
"""
from .auth import ROLES, role_of  # noqa
from .registry import ENDPOINTS


def _endpoint(method, path):
    for ep in ENDPOINTS:
        if ep["method"] == method and ep["path"] == path:
            return ep
    return None


def allowed_roles(method, path):
    ep = _endpoint(method, path)
    return list(ep["roles"]) if ep else []


def can(role, method, path):
    ep = _endpoint(method, path)
    if ep is None:
        return False
    if ep.get("public"):
        return True
    # Owner 2026-12-27: production has nothing to do with bran.
    if role == "production" and ("bran" in path
                                 or "bran" in str(ep.get("resource") or "")):
        return False
    if role in ep["roles"]:
        return True
    # MD view-as / another staff member's custody is MD-only: GM oversight
    # reads do not extend to entering a staff member's dashboard.
    if path.startswith("/api/v1/custody/staff/") or path.endswith("/view-as/"):
        return False
    return method == "GET" and role in ("md", "gm")  # oversight reads; MD never submits operational records
