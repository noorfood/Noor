"""Decimal-safe template arithmetic (2026-12-30f).

Django's add filter tries int() first, so 10.5|add:2 renders 12.
Balance templates need Total = Available + Pending exactly.
"""
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def decimal_add(value, arg):
    try:
        total = Decimal(str(value)) + Decimal(str(arg))
    except (InvalidOperation, ValueError, TypeError):
        return ""
    return format(total.normalize(), "f") \
        if total == total.to_integral_value() else format(
            total.quantize(Decimal("0.01")).normalize(), "f")
