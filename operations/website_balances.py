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
    source: Sales Managers = sold money not sent to the GM plus
    unsold SM/team packs value; Warehouses = unpaid packs at the
    MD warehouse price; General Manager = direct-sale money not
    sent to the MD plus Sales Manager money with the GM not sent
    to the MD plus bran money in the GM's hand not sent to the
    MD (each that Send-to-MD source's Available; unsold
    GM packs are never GM debt). Sent-unconfirmed GM money is
    Pending, returned separately, never MD owing and not in the
    total. Customer unpaid is returned separately, never added
    again.
    """
    from api_v1.aggregates import owed_to_company
    owed = owed_to_company()
    comp = owed.get('components') or {}
    sm = _d(comp.get('sales_managers'))
    gm = _d(comp.get('general_manager'))
    warehouse = _d(comp.get('warehouses'))
    return {
        'sales_managers': sm,
        'sm_sold_not_sent': _d(owed.get('sm_sold_money_not_sent_to_gm')),
        'sm_unsold_value': _d(owed.get('sm_unsold_packs_value')),
        'warehouses': warehouse,
        'general_manager': gm,
        'direct_not_yet_sent': _d(owed.get('direct_not_yet_sent_to_md')),
        'manager_not_yet_sent': _d(
            owed.get('manager_not_yet_sent_to_md')),
        'bran_not_yet_sent': _d(owed.get('bran_not_yet_sent_to_md')),
        'gm_to_md_pending': _d(owed.get('gm_to_md_pending')),
        'total': sm + warehouse + gm,
        'customers': _d(owed.get('with_customers')),
        'basis': ('Sales Managers (sold money not sent to GM + '
                  'unsold packs) + Warehouses (unpaid packs at MD '
                  'price) + General Manager (direct-sale and Sales '
                  'Manager and bran money not yet sent to MD). Sent to MD '
                  'waiting confirmation is Pending, separate.'),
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
