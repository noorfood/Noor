"""Safe Decimal parsing for legacy web form money/number fields.

Replaces ``float(request.POST.get(...))`` in legacy views: money is
never parsed through binary float, an invalid non-empty value raises
``ValueError`` with a plain message (the calling view shows it as a
validation error), and nothing silently becomes zero. Only a truly
empty/missing field returns the caller-supplied ``default`` — that is
the field's documented optional semantics, not a fallback for bad
input. ``NaN``/infinity and booleans are refused.
"""
from decimal import Decimal, InvalidOperation

__all__ = ["parse_decimal"]


def parse_decimal(value, label="Amount", default=None):
    """Return ``value`` as a finite Decimal or raise ValueError.

    ``label`` names the field in the validation message, e.g.
    ``parse_decimal(request.POST.get("amount"), "Amount")``.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            return Decimal(str(default))
        raise ValueError(f"{label} is required.")
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number.")
    if isinstance(value, Decimal):
        result = value
    else:
        text = str(value).strip().replace(",", "").replace("₦", "").strip()
        try:
            result = Decimal(text)
        except InvalidOperation:
            raise ValueError(
                f"{label} must be a number, for example 5000 or 5000.50."
            ) from None
    if not result.is_finite():
        raise ValueError(f"{label} must be a number, for example 5000 or 5000.50.")
    return result
