"""Website balance figures: one source, the same aggregates the app
API serves (api_v1.aggregates.owed_to_company +
api_v1.contract_b.warehouse_account_rows). Website views must not
re-derive owed/balance figures from legacy history sums."""
from decimal import Decimal


def _d(value):
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal('0')


def owed_breakdown():
    """Money owed to the company, split the way Sarah asked
    (2026-12-31): Sales Managers / Warehouses / General Manager.

    All three components come from owed_to_company, the single
    source: Sales Managers (team/customers inside), Warehouses
    outstanding, and General Manager not yet sent to MD (direct
    held/unpaid + SM money confirmed to GM - sent to MD; sent is
    Pending, never MD owing). Customer unpaid is a subset of the
    SM/GM figures, returned separately, never added again.
    """
    from api_v1.aggregates import owed_to_company
    owed = owed_to_company()
    comp = owed.get('components') or {}
    sm = _d(comp.get('sales_managers'))
    gm = _d(comp.get('general_manager'))
    warehouse = _d(comp.get('warehouses'))
    return {
        'sales_managers': sm,
        'warehouses': warehouse,
        'general_manager': gm,
        'total': sm + warehouse + gm,
        'customers': _d(owed.get('with_customers')),
        'basis': ('Sales Managers + Warehouses + General Manager '
                  'not yet sent to MD. Customer unpaid is inside '
                  'those figures, never added again.'),
    }


def friendly_reference(reference):
    """History references arrive as internal codes (cleaning_job:1).
    Show a plain record name instead of raw code."""
    text = str(reference or '').strip()
    if not text:
        return ''
    if ':' in text:
        kind, _, num = text.partition(':')
        label = kind.replace('_', ' ').replace('-', ' ').strip().title()
        return f'{label} #{num}' if num.isdigit() else label
    return text.replace('_', ' ')


def friendly_code(value):
    """snake_case / kebab-case internal code -> plain words."""
    text = str(value or '').strip()
    if not text:
        return ''
    return text.replace('_', ' ').replace('-', ' ').title()
