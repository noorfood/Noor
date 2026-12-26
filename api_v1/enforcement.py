"""Custody / credit enforcement for the API v1 dispatcher (round 2, workstream A).

Pure/service helpers only: no view, model or registry changes live here.
The coordinator calls these from the dispatcher and turns ``ApiError``
into the brief-10.1 error body ``{code, message, fields, request_id}``
(``ApiError.to_dict()`` gives everything except ``request_id``).

Canonical API statuses (matching ``views.STATUS_BY_ACTION`` and
``validate_partial``): ``pending``, ``partially_received``, ``received``,
``needs_review``, ``resolved``, ``delivered``, ``returned``, ``active``,
``suspended``, ``dismissed``, ``unread``, ``read``, ``approved``,
``rejected``.

Real bound-model statuses are accepted as *input* aliases and normalised
before the transition table is applied, so the coordinator may pass a
model row's status straight in:

    accepted / confirmed        -> received        (FinishedHandover,
                                                    ProductionTransfer,
                                                    MoneyHandover)
    disputed / review           -> needs_review    (FinishedHandover,
                                                    SalesGoodsHandover,
                                                    MoneyHandover)
    partial                     -> partially_received (FinishedHandover)
    recorded / sent / waiting /
    in_progress / pending_md /
    pending_gm                  -> pending
    rejected                    -> returned for production-handovers
                                   (ProductionTransfer 'rejected' means
                                   returned), otherwise its own terminal
                                   status (warehouse difference reported,
                                   corrections rejected)

The *returned* status is always canonical; if the coordinator writes it
back to a bound model whose choices use a legacy word (accepted /
disputed / partial / confirmed / review) it must map canonical ->
model word itself.

Money/quantity rules mirror the real schema: DecimalField(14, 2) amounts
(commerce/sales/masterdata), MasterRecord.credit_limit +
ControlConfig.default_credit_limit (None = no limit configured),
ControlConfig.cash_proof_threshold=100000 and receipt_threshold=10000.
"""
from decimal import Decimal, InvalidOperation

__all__ = [
    "ApiError",
    "validate_transition",
    "validate_partial",
    "validate_sender_receiver",
    "check_stock_reservation",
    "check_credit_limit",
    "validate_money_amount",
    "check_version",
    "cash_proof_required",
    "expense_receipt_required",
    "audit_override",
    "TERMINAL_STATUSES",
    "CASH_PROOF_THRESHOLD",
    "EXPENSE_RECEIPT_THRESHOLD",
]

CASH_PROOF_THRESHOLD = Decimal("100000")
EXPENSE_RECEIPT_THRESHOLD = Decimal("10000")
# DecimalField(max_digits=14, decimal_places=2) ceiling used across
# commerce / sales / masterdata money fields.
MAX_MONEY = Decimal("999999999999.99")
_CENT = Decimal("0.01")


class ApiError(Exception):
    """Structured API error: HTTP status + machine code + field errors.

    ``fields`` maps field name -> list of messages (same shape the
    dispatcher already emits); numeric context values inside ``fields``
    are strings so the dict is always JSON-serialisable.
    """

    def __init__(self, status, code, message, fields=None):
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.fields = fields or {}

    def to_dict(self):
        return {"code": self.code, "message": self.message, "fields": self.fields}

    def __repr__(self):
        return f"ApiError({self.status}, {self.code!r}, {self.message!r})"


# --------------------------------------------------------------------------
# Decimal coercion
# --------------------------------------------------------------------------

def _decimal(value, field, code="invalid_amount"):
    """Coerce int/str/Decimal (float via str, never binary) to Decimal.

    Rejects bool, None, blank strings, NaN and infinities with a 422.
    """
    if isinstance(value, bool) or value is None or (
        isinstance(value, str) and not value.strip()
    ):
        raise ApiError(422, code, f"{field} must be a number.",
                       {field: ["Enter a number."]})
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        raise ApiError(422, code, f"{field} must be a number.",
                       {field: ["Enter a number."]})
    if not number.is_finite():
        raise ApiError(422, code, f"{field} must be a finite number.",
                       {field: ["Enter a finite number."]})
    return number


def _field_error(field, message, **context):
    fields = {field: [message]}
    for key, value in context.items():
        fields[key] = [str(value)]
    return fields


# --------------------------------------------------------------------------
# State transitions
# --------------------------------------------------------------------------

# action -> {canonical current status: canonical new status}
_TRANSITIONS = {
    "accept": {"pending": "received", "partially_received": "received"},
    "partial": {"pending": "partially_received",
                "partially_received": "partially_received"},
    "needs_review": {"pending": "needs_review",
                     "partially_received": "needs_review"},
    "resolve": {"needs_review": "resolved"},
    "verify": {"pending": "delivered"},
    "return": {"pending": "returned", "partially_received": "returned",
               "needs_review": "returned"},
    "suspend": {"active": "suspended"},
    "dismiss": {"active": "dismissed", "suspended": "dismissed"},
    # Dismissed staff can be reinstated (registry has the endpoint and no
    # rule forbids it), so 'dismissed' is terminal for every action
    # except reinstate.
    "reinstate": {"suspended": "active", "dismissed": "active"},
    "read": {"unread": "read", "new": "read"},
    "approve": {"pending": "approved", "needs_review": "approved"},
    "reject": {"pending": "rejected", "needs_review": "rejected"},
}

_ACTION_ALIASES = {
    "dispute": "needs_review",
    "flag": "needs_review",
    "partial_receipt": "partial",
    "partially_received": "partial",
    "receipts": "partial",
    "returns": "return",
    "decision_approve": "approve",
    "decision_reject": "reject",
}

_STATUS_ALIASES = {
    "accepted": "received",
    "confirmed": "received",
    "disputed": "needs_review",
    "review": "needs_review",
    "partial": "partially_received",
    "recorded": "pending",
    "sent": "pending",
    "waiting": "pending",
    "in_progress": "pending",
    "pending_md": "pending",
    "pending_gm": "pending",
    "closed": "resolved",
    "completed": "resolved",
    "verified": "delivered",
}

TERMINAL_STATUSES = frozenset({
    "received", "resolved", "delivered", "returned",
    "read", "approved", "rejected",
})

# Known resources restrict which actions make sense; unknown resources
# fall through to the generic table above.
_CUSTODY_ACTIONS = frozenset(
    {"accept", "partial", "needs_review", "resolve", "return"})
_RESOURCE_ACTIONS = {
    "finished-handovers": _CUSTODY_ACTIONS,
    "handovers": _CUSTODY_ACTIONS,
    "sales-handovers": _CUSTODY_ACTIONS,
    "direct-sales-issues": _CUSTODY_ACTIONS,
    "production-handovers": _CUSTODY_ACTIONS,
    "money-handovers": _CUSTODY_ACTIONS,
    "cleaning-jobs": _CUSTODY_ACTIONS,
    "warehouse-deliveries": frozenset(
        {"verify", "accept", "partial", "needs_review", "resolve", "return"}),
    "staff": frozenset({"suspend", "dismiss", "reinstate"}),
    "users": frozenset({"suspend", "dismiss", "reinstate"}),
    "notifications": frozenset({"read"}),
    "corrections": frozenset({"approve", "reject", "resolve", "needs_review"}),
    "stock-adjustments": frozenset({"approve", "reject", "resolve", "needs_review"}),
}


def _norm_word(value):
    return str(value or "").strip().lower().replace("_", "-") if value is not None else ""


def validate_transition(resource, current_status, action):
    """Return the new canonical status, or raise 409 ``invalid_transition``.

    ``resource`` is the registry resource name (e.g. ``finished-handovers``,
    ``staff``, ``notifications``); underscores are accepted. Terminal
    statuses (received/resolved/delivered/returned/read/approved/rejected,
    and dismissed for everything except reinstate) cannot transition.
    A disputed record must be resolved before it can be accepted.
    """
    res = _norm_word(resource)
    act = str(action or "").strip().lower()
    act = _ACTION_ALIASES.get(act, act)
    # Owner 2026-12-26: receiver reject == return the handover (goods
    # stay with the sender). Corrections keep their own reject.
    if act == "reject" and res in (
            "production-handovers", "finished-handovers",
            "sales-handovers", "direct-sales-issues", "money-handovers",
            "handovers", "warehouse-deliveries", "cleaning-jobs"):
        act = "return"
    current = str(current_status or "").strip().lower()
    if current == "rejected" and res == "production-handovers":
        current = "returned"
    current = _STATUS_ALIASES.get(current, current)

    def invalid(reason):
        return ApiError(
            409, "invalid_transition", reason,
            {"status": [f"Cannot {act or 'act'} a record that is "
                        f"{current or 'in an unknown state'}."],
             "action": [act], "current_status": [current],
             "resource": [res]})

    if act not in _TRANSITIONS:
        raise invalid(f"Unknown action '{action}'.")
    allowed_actions = _RESOURCE_ACTIONS.get(res)
    if allowed_actions is not None and act not in allowed_actions:
        raise invalid(f"Action '{act}' does not apply to {res}.")
    if current in TERMINAL_STATUSES:
        raise invalid(f"This record is already {current} and cannot change.")
    new_status = _TRANSITIONS[act].get(current)
    if new_status is None:
        raise invalid(
            f"Cannot {act} a record that is {current or 'in an unknown state'}.")
    return new_status


# --------------------------------------------------------------------------
# Partial receipts (goods packs or money amounts; Decimal throughout)
# --------------------------------------------------------------------------

def validate_partial(sent_qty, received_qty, already_received=0):
    """Validate one partial receipt against the sent quantity.

    All quantities are Decimal-coerced. ``sent_qty`` and ``received_qty``
    must be > 0, ``already_received`` >= 0, and the cumulative received
    (already + this receipt) must not exceed what was sent, else 422
    ``partial_exceeds_sent``. Returns ``"received"`` when the cumulative
    total exactly completes the sent quantity, else
    ``"partially_received"``.
    """
    sent = _decimal(sent_qty, "sent_qty", "invalid_quantity")
    received = _decimal(received_qty, "received_qty", "invalid_quantity")
    already = _decimal(already_received, "already_received", "invalid_quantity")
    if sent <= 0:
        raise ApiError(422, "invalid_quantity", "Sent quantity must be above zero.",
                       _field_error("sent_qty", "Must be above zero.", sent_qty=sent))
    if received <= 0:
        raise ApiError(422, "invalid_quantity",
                       "Received quantity must be above zero.",
                       _field_error("received_qty", "Must be above zero.",
                                    received_qty=received))
    if already < 0:
        raise ApiError(422, "invalid_quantity",
                       "Already-received quantity cannot be negative.",
                       _field_error("already_received", "Cannot be negative.",
                                    already_received=already))
    cumulative = already + received
    if cumulative > sent:
        raise ApiError(
            422, "partial_exceeds_sent",
            "Received quantity is more than what was sent.",
            _field_error("received_qty",
                         "Total received cannot be more than what was sent.",
                         sent_qty=sent, already_received=already,
                         received_qty=received, cumulative=cumulative))
    return "received" if cumulative == sent else "partially_received"


# --------------------------------------------------------------------------
# Sender / receiver custody
# --------------------------------------------------------------------------

# Only the named receiver may do these; resolve/verify are third-party
# (GM/MD) acts and are not receiver-only.
_RECEIVER_ONLY_ACTIONS = frozenset(
    {"accept", "needs_review", "partial", "return", "reject"})


def _norm_id(value):
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    # 0 / "0" is never a real user or attachment id; treat as missing.
    return "" if text in ("", "0") else text


def validate_sender_receiver(sender_id, receiver_id, actor_id, action):
    """Enforce receiver-only custody actions. Returns True when allowed.

    - Missing receiver -> 422 ``missing_receiver``; missing sender ->
      422 ``missing_sender``; sender == receiver -> 422
      ``sender_is_receiver`` (mirrors MoneyHandover's distinct-people
      constraint).
    - For accept/dispute(needs_review)/partial/return the actor must be
      the receiver: the sender acting on their own handover -> 403
      ``sender_cannot_accept`` (accept) / ``wrong_receiver`` (others);
      any other non-receiver (or missing actor) -> 403 ``wrong_receiver``.
    - Other actions (resolve, verify, suspend, ...) only get the
      sender/receiver sanity checks above.
    Ids are compared as strings, so int 7 and "7" are the same person.
    """
    sender, receiver, actor = _norm_id(sender_id), _norm_id(receiver_id), _norm_id(actor_id)
    act = str(action or "").strip().lower()
    act = _ACTION_ALIASES.get(act, act)
    if not receiver:
        raise ApiError(422, "missing_receiver", "A receiver is required.",
                       {"receiver_id": ["Required."]})
    if not sender:
        raise ApiError(422, "missing_sender", "A sender is required.",
                       {"sender_id": ["Required."]})
    if sender == receiver:
        raise ApiError(422, "sender_is_receiver",
                       "Sender and receiver cannot be the same person.",
                       {"receiver_id": ["Cannot be the sender."],
                        "sender_id": [sender], "receiver_id_value": [receiver]})
    if act in _RECEIVER_ONLY_ACTIONS:
        if actor and actor == sender:
            code = "sender_cannot_accept" if act == "accept" else "wrong_receiver"
            raise ApiError(403, code,
                           "The sender cannot accept their own handover."
                           if act == "accept" else
                           "Only the receiver can do this.",
                           {"actor_id": ["Sender cannot act as receiver."],
                            "sender_id": [sender], "receiver_id": [receiver]})
        if not actor or actor != receiver:
            raise ApiError(403, "wrong_receiver",
                           "Only the named receiver can do this.",
                           {"actor_id": ["Not the receiver."],
                            "receiver_id": [receiver]})
    return True


# --------------------------------------------------------------------------
# Stock reservation
# --------------------------------------------------------------------------

def check_stock_reservation(available, requested, already_reserved=0):
    """Check a stock reservation against on-hand stock.

    ``available`` is stock on hand *before* reservations; free stock is
    ``available - already_reserved``. ``requested`` must be > 0. When the
    request exceeds free stock -> 422 ``insufficient_stock``. Requesting
    exactly the free stock is allowed. On success returns a dict of
    Decimals: available, already_reserved, requested, free, remaining_after.
    """
    on_hand = _decimal(available, "available", "invalid_quantity")
    want = _decimal(requested, "requested", "invalid_quantity")
    reserved = _decimal(already_reserved, "already_reserved", "invalid_quantity")
    if on_hand < 0:
        raise ApiError(422, "invalid_quantity", "Available stock cannot be negative.",
                       _field_error("available", "Cannot be negative.", available=on_hand))
    if reserved < 0:
        raise ApiError(422, "invalid_quantity", "Reserved stock cannot be negative.",
                       _field_error("already_reserved", "Cannot be negative.",
                                    already_reserved=reserved))
    if want <= 0:
        raise ApiError(422, "invalid_quantity", "Requested quantity must be above zero.",
                       _field_error("requested", "Must be above zero.", requested=want))
    free = on_hand - reserved
    if want > free:
        raise ApiError(
            422, "insufficient_stock", "Not enough stock available.",
            _field_error("requested", "More than the stock available.",
                         available=on_hand, already_reserved=reserved,
                         free=max(free, Decimal("0")), requested=want))
    return {"available": on_hand, "already_reserved": reserved,
            "requested": want, "free": free, "remaining_after": free - want}


# --------------------------------------------------------------------------
# Credit limit
# --------------------------------------------------------------------------

def check_credit_limit(outstanding, new_credit_amount, limit,
                       override=False, actor_role=None):
    """Check new credit against a customer's limit.

    Projected total is ``outstanding + new_credit_amount``; landing
    exactly on the limit is allowed. ``limit=None`` means no limit is
    configured (MasterRecord.credit_limit and
    ControlConfig.default_credit_limit both null): allowed, flagged with
    ``limit_configured=False`` so the coordinator can surface it.

    Over the limit: allowed only with ``override=True`` *and*
    ``actor_role='md'``. An override attempt by anyone else -> 403
    ``credit_override_forbidden``; no override -> 422
    ``credit_limit_exceeded`` (the MD must override explicitly).

    Returns a dict: allowed, override (True only when an MD override was
    actually needed and used — pass it to ``audit_override`` for
    logging), over_limit, limit_configured, outstanding,
    new_credit_amount, limit, projected_total, excess, headroom
    (Decimals; limit/headroom are None when no limit is configured).
    A negative outstanding (customer in credit) counts as zero owed.
    """
    owed = _decimal(outstanding, "outstanding")
    new_credit = _decimal(new_credit_amount, "new_credit_amount")
    if new_credit < 0:
        raise ApiError(422, "invalid_amount", "New credit cannot be negative.",
                       _field_error("new_credit_amount", "Cannot be negative.",
                                    new_credit_amount=new_credit))
    owed = max(owed, Decimal("0"))
    projected = owed + new_credit
    role = str(actor_role or "").strip().lower()

    if limit is None:
        return {"allowed": True, "override": False, "over_limit": False,
                "limit_configured": False, "outstanding": owed,
                "new_credit_amount": new_credit, "limit": None,
                "projected_total": projected, "excess": Decimal("0"),
                "headroom": None}

    cap = _decimal(limit, "credit_limit")
    if cap < 0:
        raise ApiError(422, "invalid_amount", "Credit limit cannot be negative.",
                       _field_error("credit_limit", "Cannot be negative.",
                                    credit_limit=cap))
    excess = projected - cap
    if excess <= 0:
        return {"allowed": True, "override": False, "over_limit": False,
                "limit_configured": True, "outstanding": owed,
                "new_credit_amount": new_credit, "limit": cap,
                "projected_total": projected, "excess": Decimal("0"),
                "headroom": cap - projected}
    if override and role == "md":
        return {"allowed": True, "override": True, "over_limit": True,
                "limit_configured": True, "outstanding": owed,
                "new_credit_amount": new_credit, "limit": cap,
                "projected_total": projected, "excess": excess,
                "headroom": cap - projected}
    fields = _field_error(
        "new_credit_amount", "This takes the customer over the credit limit.",
        outstanding=owed, new_credit_amount=new_credit, credit_limit=cap,
        projected_total=projected, excess=excess)
    if override:
        raise ApiError(403, "credit_override_forbidden",
                       "Only the MD can override a credit limit.", fields)
    raise ApiError(422, "credit_limit_exceeded",
                   "This takes the customer over the credit limit.", fields)


# --------------------------------------------------------------------------
# Money amounts and proof thresholds
# --------------------------------------------------------------------------

def validate_money_amount(amount, field="amount"):
    """Return ``amount`` as a 2dp Decimal, or raise 422.

    Must be > 0, have at most 2 decimal places, and fit
    DecimalField(14, 2). Codes: ``invalid_amount`` for non-numbers,
    ``amount_not_positive``, ``amount_too_precise``, ``amount_too_large``.
    """
    value = _decimal(amount, field)
    if value <= 0:
        raise ApiError(422, "amount_not_positive", "Amount must be above zero.",
                       _field_error(field, "Must be above zero.", **{field + "_value": value}))
    if value != value.quantize(_CENT):
        raise ApiError(422, "amount_too_precise",
                       "Amount can have at most 2 decimal places.",
                       _field_error(field, "At most 2 decimal places.",
                                    **{field + "_value": value}))
    if value > MAX_MONEY:
        raise ApiError(422, "amount_too_large", "Amount is too large.",
                       _field_error(field, "Too large.", **{field + "_value": value}))
    return value.quantize(_CENT)


def _proof_required(amount, attachment_id, threshold, code, message):
    value = validate_money_amount(amount)
    cap = _decimal(threshold, "threshold")
    if value > cap and not _norm_id(attachment_id):
        raise ApiError(422, code, message,
                       _field_error("attachment_id", "Proof is required for this amount.",
                                    amount=value, threshold=cap))
    return True


def cash_proof_required(amount, attachment_id, threshold=None):
    """Cash strictly above the threshold (default 100000, ControlConfig
    .cash_proof_threshold) needs a proof attachment. Exactly at the
    threshold does not. Raises 422 ``cash_proof_required``; returns True
    when satisfied. The amount itself is money-validated first."""
    return _proof_required(
        amount, attachment_id,
        CASH_PROOF_THRESHOLD if threshold is None else threshold,
        "cash_proof_required",
        "Cash above the limit needs a proof attachment.")


def expense_receipt_required(amount, attachment_id, threshold=None):
    """Expenses strictly above the threshold (default 10000, ControlConfig
    .receipt_threshold) need a receipt attachment. Exactly at the
    threshold does not. Raises 422 ``expense_receipt_required``; returns
    True when satisfied. The amount itself is money-validated first."""
    return _proof_required(
        amount, attachment_id,
        EXPENSE_RECEIPT_THRESHOLD if threshold is None else threshold,
        "expense_receipt_required",
        "Expenses above the limit need a receipt attachment.")


# --------------------------------------------------------------------------
# Optimistic-lock version check
# --------------------------------------------------------------------------

def check_version(current_version, supplied):
    """409 ``version_conflict`` when a supplied version is stale.

    ``supplied=None`` (client sent no version) always passes. Numeric
    versions compare numerically, so 3 and "3" match. Returns True.
    """
    if supplied is None:
        return True
    if isinstance(supplied, bool) or isinstance(current_version, bool):
        raise ApiError(422, "invalid_version", "Version must be a number.",
                       {"version": ["Enter a number."]})

    def norm(v):
        try:
            return ("num", Decimal(str(v).strip()))
        except (InvalidOperation, ValueError, AttributeError):
            return ("str", str(v).strip())

    if norm(current_version) != norm(supplied):
        raise ApiError(409, "version_conflict",
                       "This record changed since you loaded it. Reload and try again.",
                       {"version": ["Stale version."],
                        "current_version": [str(current_version)],
                        "supplied_version": [str(supplied)]})
    return True


# --------------------------------------------------------------------------
# Credit-override audit trail
# --------------------------------------------------------------------------

def audit_override(*, actor_id=None, actor_role=None, customer_id=None,
                   credit_result=None, outstanding=None, new_credit_amount=None,
                   limit=None, projected_total=None, excess=None,
                   reference="", reason="", **extra):
    """Write an ApiRecord(kind='credit_override') for an MD override.

    Pass the dict returned by ``check_credit_limit`` as ``credit_result``
    and/or the individual values (explicit values win). Decimals are
    stored as strings in the JSON payload. Returns the created record,
    or None when the ApiRecord model is not importable in this install.
    Database errors are not swallowed.
    """
    try:
        from .models import ApiRecord
    except Exception:
        return None
    result = dict(credit_result or {})
    payload = {
        "customer_id": None if customer_id is None else str(customer_id),
        "actor_role": str(actor_role or ""),
        "reason": str(reason or ""),
        "outstanding": str(outstanding if outstanding is not None
                           else result.get("outstanding", "")),
        "new_credit_amount": str(new_credit_amount if new_credit_amount is not None
                                 else result.get("new_credit_amount", "")),
        "credit_limit": str(limit if limit is not None
                            else result.get("limit", "")),
        "projected_total": str(projected_total if projected_total is not None
                               else result.get("projected_total", "")),
        "excess": str(excess if excess is not None else result.get("excess", "")),
        "override": True,
    }
    for key, value in extra.items():
        payload[key] = str(value) if isinstance(value, Decimal) else value
    owner_id = None
    if actor_id is not None and str(actor_id).strip().lstrip("-").isdigit():
        owner_id = int(actor_id)
    return ApiRecord.objects.create(
        kind="credit_override",
        reference=str(reference or "")[:80],
        status="recorded",
        parent_id="" if customer_id is None else str(customer_id)[:80],
        payload=payload,
        owner_id=owner_id,
        owner_role=str(actor_role or "")[:40],
    )
