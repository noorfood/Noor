"""Sarah corrections 2026-12-29d, server side.

2  evidence-photo permission parties (attachment owner, parties to a
   record that references the attachment, MD/GM oversight).
4  who-holds-what pending + recent-history payload shape.
5  MD read-only view-as context parsing (dispatch enforces it).
7  ETag/304 helpers, short-TTL dashboard/home response cache,
   batched home payload.
1/6 MD dashboard cards: every figure in one response, flattened.

Contract for the app: corrections-2026-12-29d-server-contract.md
(server root).
"""
import hashlib
import json
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache as _django_cache
from django.http import HttpResponse, JsonResponse

# ---------------------------------------------------------------- view-as
# Query/header/body keys that carry view-as context. `staff_id` is a
# view-as key in the QUERY string only: in a body it is a legitimate
# field (opening balances, role changes) and must not block writes.
_VIEW_AS_QUERY_KEYS = ("view_as", "view_as_id", "as_staff_id", "staff_id")
_VIEW_AS_BODY_KEYS = ("view_as", "view_as_id", "as_staff_id")


def view_as_raw(request, body=None):
    """Raw view-as target id from query/header/body, or None.

    A present-but-empty/false value is no context (app may always
    send view_as= when not viewing)."""
    for key in _VIEW_AS_QUERY_KEYS:
        value = request.GET.get(key)
        if value not in (None, "", "0", "false", "False"):
            return value
    header = request.headers.get("X-View-As-Staff-Id")
    if header not in (None, "", "0"):
        return header
    if isinstance(body, dict):
        for key in _VIEW_AS_BODY_KEYS:
            value = body.get(key)
            if value not in (None, "", 0, "0", False):
                return value
    return None


# ------------------------------------------------------------------- ETag
def _normalised_body(content):
    """JSON body without the per-response request_id, canonicalised,
    so identical figures hash identically across requests."""
    try:
        data = json.loads(content or b"{}")
    except Exception:
        return content or b""
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k != "request_id"}
        return json.dumps(data, sort_keys=True,
                          separators=(",", ":")).encode()
    return content or b""


def etag_for(content):
    digest = hashlib.sha256(_normalised_body(content)).hexdigest()
    return 'W/"%s"' % digest[:32]


def apply_etag(request, response):
    """Weak ETag + 304 for GET JSON API responses (2026-12-29d 7).

    Only 200 JSON bodies; file downloads keep their own
    private/no-store headers and are never 304'd here."""
    if request.method != "GET" or response.status_code != 200:
        return response
    if "application/json" not in (response.get("Content-Type") or ""):
        return response
    if getattr(response, "streaming", False):
        return response
    etag = etag_for(response.content)
    response["ETag"] = etag
    response["Cache-Control"] = "private, max-age=0, must-revalidate"
    response["Vary"] = "Authorization"
    sent = request.headers.get("If-None-Match") or ""
    candidates = [c.strip() for c in sent.split(",") if c.strip()]
    if etag in candidates or "*" in candidates:
        not_modified = HttpResponse(status=304)
        not_modified["ETag"] = etag
        not_modified["Cache-Control"] = response["Cache-Control"]
        not_modified["Vary"] = "Authorization"
        return not_modified
    return response


# ------------------------------------------------- dashboard/home cache
def dashboard_cache_ttl():
    try:
        ttl = int(getattr(settings, "NOOR_DASHBOARD_CACHE_TTL", 0) or 0)
    except (TypeError, ValueError):
        ttl = 0
    return max(0, min(ttl, 30))


_CACHEABLE_PREFIXES = ("/api/v1/dashboards/", "/api/v1/home/",
                       "/api/v1/oversight/")


def _cache_key(request, user, role, view_as_target_id):
    query = "&".join("%s=%s" % (k, request.GET[k])
                     for k in sorted(request.GET)
                     if k not in _VIEW_AS_QUERY_KEYS)
    raw = "|".join([request.path, query, str(getattr(user, "pk", "")),
                    str(role or ""), str(view_as_target_id or "")])
    return "noor-dash:" + hashlib.sha256(raw.encode()).hexdigest()


def cached_dashboard_response(request, user, role, view_as_target_id):
    if dashboard_cache_ttl() <= 0 or request.method != "GET":
        return None
    if not request.path.startswith(_CACHEABLE_PREFIXES):
        return None
    body = _django_cache.get(
        _cache_key(request, user, role, view_as_target_id))
    if not isinstance(body, dict):
        return None
    body = dict(body)
    body["request_id"] = uuid.uuid4().hex
    return JsonResponse(body, status=200)


def store_dashboard_response(request, user, role, view_as_target_id,
                             response):
    ttl = dashboard_cache_ttl()
    if ttl <= 0 or request.method != "GET" or response.status_code != 200:
        return
    if not request.path.startswith(_CACHEABLE_PREFIXES):
        return
    if "application/json" not in (response.get("Content-Type") or ""):
        return
    try:
        body = json.loads(response.content or b"{}")
    except Exception:
        return
    if isinstance(body, dict):
        _django_cache.set(
            _cache_key(request, user, role, view_as_target_id),
            body, timeout=ttl)


def invalidate_dashboard_cache():
    """Any successful write clears cached aggregates (next read is
    fresh); other staff writes age out within the TTL (<=30s)."""
    try:
        _django_cache.clear()
    except Exception:
        pass


# ------------------------------------------------------------- evidence
_PARTY_ID_FIELDS = (
    "sender_id", "sent_by_id", "recipient_id", "receiver_id",
    "recorded_by_id", "issued_by_id", "received_by_id",
    "requested_by_id", "officer_id", "owner_id", "created_by_id",
    "confirmed_by_id", "decided_by_id", "other_party_id",
    "sales_manager_id", "shortage_by_id",
)


def attachment_party_ids(att):
    """Staff ids who are a party to a record referencing this
    attachment as evidence/proof (money handover, expense, or a
    generic ApiRecord payload carrying the attachment id)."""
    parties = set()
    if getattr(att, "owner_id", None):
        parties.add(att.owner_id)
    att_id = str(att.pk)
    from django.apps import apps
    for label in ("commerce.MoneyHandover",
                  "pricing.OperationalExpense"):
        try:
            model = apps.get_model(label)
        except (LookupError, ValueError):
            continue
        for obj in model.objects.filter(attachment_id=att_id)[:50]:
            for field in _PARTY_ID_FIELDS:
                value = getattr(obj, field, None)
                if value:
                    parties.add(value)
    try:
        from .models import ApiRecord
        for rec in ApiRecord.objects.filter(
                payload__attachment_id=att_id)[:50]:
            if rec.owner_id:
                parties.add(rec.owner_id)
            payload = rec.payload or {}
            for field in _PARTY_ID_FIELDS:
                value = payload.get(field)
                if str(value or "").isdigit():
                    parties.add(int(value))
    except Exception:
        pass
    return parties


def attachment_allowed(att, user, role):
    """Evidence photo: uploader, a party to the referencing record,
    or MD/GM oversight. Never unauthenticated, never other staff."""
    if user is None:
        return False
    if role in ("md", "gm"):
        return True
    return user.pk in attachment_party_ids(att)


# ------------------------------------------------------------ MD cards
def _dec(v):
    try:
        return Decimal(str(v or 0))
    except Exception:
        return Decimal("0")


def _s(v):
    return format(_dec(v).quantize(Decimal("0.01")), "f")


def md_cards(figures):
    """Every MD dashboard card figure in one place (1/6).

    Each card: {value, maize, wheat, available, pending, unit,
    unknown_reason}. value is a real decimal string (0.00 when the
    factory genuinely holds none); it is null ONLY with an
    unknown_reason when the figure is genuinely unknown (flour
    holding recorded as unknown), never because a field is missing.
    """
    stages = {s.get("stage"): s
              for s in figures.get("dashboard_stages") or []}
    totals = figures.get("md_totals") or {}
    owed = figures.get("owed_to_company") or {}
    channels = figures.get("sales_by_channel") or {}

    def stage_card(name, unit):
        st = stages.get(name) or {}
        return {"value": st.get("total"), "total": st.get("total"),
                "maize": st.get("maize"),
                "wheat": st.get("wheat"),
                "available": st.get("available"),
                "pending": st.get("pending"),
                "available_maize": st.get("available_maize"),
                "available_wheat": st.get("available_wheat"),
                "pending_maize": st.get("pending_maize"),
                "pending_wheat": st.get("pending_wheat"),
                "unit": unit, "unknown_reason": None}

    def money_card(value):
        return {"value": value, "maize": None, "wheat": None,
                "available": value, "pending": "0.00",
                "unit": "NGN", "unknown_reason": None}

    cards = {
        "raw": stage_card("raw", "bags"),
        "clean": stage_card("clean", "bags"),
        "with_cleaners": stage_card("with_cleaners", "bags"),
        "production_bags": stage_card("production", "bags"),
        "production_flour": stage_card("mill", "kg"),
        "production_packs": stage_card("pack", "packs"),
        "finished": {
            **stage_card("finished", "packs"),
            "value": totals.get("finished_packs"),
            "total": totals.get("finished_packs"),
            "maize": totals.get("finished_maize"),
            "wheat": totals.get("finished_wheat"),
            "available": totals.get("finished_available"),
            "pending": totals.get("finished_pending")},
        "sales_managers": {
            **stage_card("sales", "packs"),
            "value": totals.get("sales_manager_packs"),
            "total": totals.get("sales_manager_packs"),
            "maize": totals.get("sales_manager_maize"),
            "wheat": totals.get("sales_manager_wheat"),
            "available": totals.get("sales_manager_available"),
            "pending": totals.get("sales_manager_pending")},
        "warehouse": stage_card("warehouse", "packs"),
        "bran": stage_card("bran", "bags"),
        # Raw & clean = raw store + clean store only, every field
        # from those same rows (2026-12-30f): value = maize + wheat
        # = available + pending. Bags with cleaners are the
        # with_cleaners card / clean stage, never mixed in here.
        "raw_clean": {
            "value": totals.get("raw_clean_bags"),
            "total": totals.get("raw_clean_bags"),
            "maize": totals.get("raw_clean_maize"),
            "wheat": totals.get("raw_clean_wheat"),
            "available": totals.get("raw_clean_available"),
            "pending": totals.get("raw_clean_pending"),
            "available_maize": totals.get(
                "raw_clean_available_maize"),
            "available_wheat": totals.get(
                "raw_clean_available_wheat"),
            "pending_maize": totals.get("raw_clean_pending_maize"),
            "pending_wheat": totals.get("raw_clean_pending_wheat"),
            "unit": "bags", "unknown_reason": None},
        "company_packs": {
            "value": totals.get("company_packs"),
            "total": totals.get("company_packs"),
            "maize": totals.get("company_maize"),
            "wheat": totals.get("company_wheat"),
            "available": totals.get("company_available"),
            "pending": totals.get("company_pending"),
            "unit": "packs", "unknown_reason": None},
        "owed_to_company": {
            **money_card(owed.get("owed_total")),
            "components": owed.get("components"),
            "component_rows": owed.get("component_rows"),
            "sm_sold_money_not_sent_to_gm":
                owed.get("sm_sold_money_not_sent_to_gm"),
            "sm_unsold_packs_value":
                owed.get("sm_unsold_packs_value"),
            "direct_not_yet_sent_to_md":
                owed.get("direct_not_yet_sent_to_md"),
            "manager_not_yet_sent_to_md":
                owed.get("manager_not_yet_sent_to_md"),
            "gm_to_md_pending": owed.get("gm_to_md_pending"),
            "basis": owed.get("basis")},
        "owed_with_sales_managers": money_card(
            owed.get("with_sales_managers")),
        "owed_with_warehouses": money_card(
            owed.get("with_warehouses")),
        "owed_warehouse_outstanding": money_card(
            owed.get("warehouse_outstanding")),
        "owed_with_general_manager": money_card(
            owed.get("with_general_manager")),
        "owed_gm_not_yet_sent_to_md": money_card(
            owed.get("gm_not_yet_sent_to_md")),
        "owed_with_customers": money_card(owed.get("with_customers")),
        "customer_owed": money_card(totals.get("customer_owed_total")),
        "sales_today": {
            "value": totals.get("sales_today_amount"),
            "packs": totals.get("sales_today_packs"),
            "unit": "NGN", "unknown_reason": None},
        "sales_week": {
            "value": totals.get("sales_week_amount"),
            "packs": totals.get("sales_week_packs"),
            "unit": "NGN", "unknown_reason": None},
        "sales_managers_sales": {
            "value": (channels.get("sales_managers") or {}).get("amount"),
            "packs": (channels.get("sales_managers") or {}).get("packs"),
            "unit": "NGN", "unknown_reason": None},
        "direct_sales": {
            "value": (channels.get("direct") or {}).get("amount"),
            "packs": (channels.get("direct") or {}).get("packs"),
            "unit": "NGN", "unknown_reason": None},
        "warehouse_sales": {
            "value": (channels.get("warehouse") or {}).get("amount"),
            "packs": (channels.get("warehouse") or {}).get("packs"),
            "unit": "NGN", "unknown_reason": None},
        "bran_sales": {
            "value": (channels.get("bran") or {}).get("amount"),
            "bags": (channels.get("bran") or {}).get("bags"),
            "packs": "0.00",
            "unit": "NGN", "unknown_reason": None,
            "basis": "Bran money received; bags separate."},
        "sales_total": {
            "value": (channels.get("total") or {}).get("amount"),
            "packs": (channels.get("total") or {}).get("packs"),
            "unit": "NGN", "unknown_reason": None,
            "basis": channels.get("basis")},
    }
    # Genuinely unknown flour: a PowderHolding with kg NULL means an
    # officer's flour was never counted; the known total would lie.
    try:
        from django.apps import apps
        Powder = apps.get_model("bag_stock.PowderHolding")
        unknown = Powder.objects.filter(kg__isnull=True).count()
    except Exception:
        unknown = 0
    if unknown:
        cards["production_flour"]["unknown_reason"] = (
            "Flour in hand is unknown for %d officer record(s); "
            "value is the known flour only." % unknown)
        cards["production_flour"]["unknown_officers"] = unknown
    return cards


# ------------------------------------------------------------- home (7)
_DASHBOARD_PATHS = {
    "md": "/api/v1/dashboards/md/",
    "gm": "/api/v1/dashboards/general-manager/",
    "raw_store": "/api/v1/dashboards/raw-store/",
    "production": "/api/v1/dashboards/production/",
    "finished_store": "/api/v1/dashboards/finished-store/",
    "sales_manager": "/api/v1/dashboards/sales-manager/",
}


def home_payload(user, role, month=None):
    """One batched home response: dashboard figures + custody
    balances + needs-action rows/count + notification counts, all
    scoped to (user, role) -- under MD view-as that is the viewed
    staff member. Reuses the same builders as the separate
    endpoints, so figures cannot disagree."""
    from . import aggregates as AG
    from .custody import custody_payload
    from .notifications import needs_action_count, unread_count
    figures = AG.dashboard_figures(role, user, month=month)
    custody = custody_payload(user, role_override=role, month=month)
    needs_rows = AG.needs_action_rows(user, role)
    unread = unread_count(user.pk)
    needs_count = needs_action_count(user.pk)
    try:
        from .role_management import cover_context
        _cover = cover_context(user)
    except Exception:
        _cover = None
    return {
        "role": role,
        "month": figures.get("month"),
        "month_basis": figures.get("month_basis"),
        "cover": _cover, "cover_context": _cover,
        "is_covering": _cover is not None,
        "dashboard_path": _DASHBOARD_PATHS.get(role),
        "figures": figures,
        "cards": figures.get("cards"),
        "custody": custody,
        "balances": custody.get("balances"),
        "totals": custody.get("totals"),
        "stock_by_location": custody.get("stock_by_location"),
        "needs_action": needs_rows,
        "needs_action_count": needs_count,
        "notifications_unread": unread,
        "unread_count": unread,
        "quick_counts": {"notifications_unread": unread,
                         "unread_count": unread,
                         "needs_action_count": needs_count},
    }
