"""Per-request memoisation for read (GET) API calls, 2026-12-29d.

One dashboard/home request used to recompute the same role, user,
price, stock-location and aggregate figures many times (measured
1,442 queries for the MD dashboard with 15 handovers seeded).
dispatch() opens a cache scope for GET requests only; mutations
never run inside it, so a role/price/stock change made by a write
is visible to the very next read. Outside a scope (management
commands, direct service calls in tests) memo() is a pass-through.
"""
import copy
from contextlib import contextmanager
from contextvars import ContextVar

_cache = ContextVar("noor_request_cache", default=None)
_view_as = ContextVar("noor_view_as", default=None)


@contextmanager
def request_scope(view_as=None):
    token = _cache.set({})
    vtoken = _view_as.set(view_as)
    try:
        yield
    finally:
        _cache.reset(token)
        _view_as.reset(vtoken)


def active():
    return _cache.get() is not None


def view_as_context():
    """{'actor_id','target_id','target_role'} while MD view-as reads."""
    return _view_as.get()


def memo(key, fn, copy_result=True):
    cache = _cache.get()
    if cache is None:
        return fn()
    if key not in cache:
        cache[key] = fn()
    value = cache[key]
    # Callers mutate dicts/lists they are handed (dashboard figures,
    # handover rows); hand out a copy so one caller cannot poison
    # the next. Scalars/Decimals/None copy cheaply.
    return copy.deepcopy(value) if copy_result else value


def put(key, value):
    cache = _cache.get()
    if cache is not None:
        cache[key] = value
