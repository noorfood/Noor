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
    # Machines list/name-adding removed (owner 2026-12-27): 410.
    if ep.get("resource") == "machines" or path.startswith("/api/v1/machines"):
        return False
    if ep.get("public"):
        return True
    roles = list(role) if isinstance(role, (list, tuple, set)) else [role]
    # Owner 2026-12-27: production has nothing to do with bran. A holder
    # covering another role may use both roles, except production+bran.
    usable = [r for r in roles if not (
        r == "production" and ("bran" in path
                               or "bran" in str(ep.get("resource") or "")))]
    if any(r in ep["roles"] for r in usable):
        return True
    # MD view-as / another staff member's custody is MD-only: GM oversight
    # reads do not extend to entering a staff member's dashboard.
    if path.startswith("/api/v1/custody/staff/") or path.endswith("/view-as/"):
        return False
    return method == "GET" and any(r in ("md", "gm") for r in usable)  # oversight reads
