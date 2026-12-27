"""Single source for production flag tiers (owner 2026-12-25/27).

Milling: expected flour is 83 kg per clean bag; example 10 bags =
830 kg expected, >=820 ok, >815 and <820 warning (GM), <=815
critical (MD). Ratios so it scales per bag count.

Packaging: flour used is calculated and locked as packs x pack
size, so there is no excess to tier: packaging is always normal.
No packaging warning/critical tier exists any more.
"""
from decimal import Decimal

EXPECTED_FLOUR_KG_PER_BAG = Decimal("83")
MILLING_OK_RATIO = Decimal(820) / Decimal(830)
MILLING_WARNING_RATIO = Decimal(815) / Decimal(830)


def milling_flag(powder_kg, bags):
    """Return 'ok' | 'warning' | 'critical' for a milling record."""
    expected = EXPECTED_FLOUR_KG_PER_BAG * Decimal(str(bags or 0))
    powder = Decimal(str(powder_kg or 0))
    if expected <= 0:
        return "critical"
    if powder >= expected * MILLING_OK_RATIO:
        return "ok"
    if powder > expected * MILLING_WARNING_RATIO:
        return "warning"
    return "critical"


def packaging_flag(packs=None, pack_size_kg=None):
    """Packaging flour is packs x pack size by construction: normal."""
    return "normal"
