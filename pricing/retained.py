"""Retained-at-sale commission (owner spec 2026-12-25).

The MD sets a commission percentage per pack (CommissionConfig, per
material / pack size, effective-dated). At the moment a pack is sold the
seller keeps that percentage of the pack price -- the commission is
already with them, there is no approve/pay flow for it. What the seller
accumulates and must send on is the expected company money:
gross - commission. Any numbers in owner messages are examples only;
nothing here hardcodes a rate or a price.
"""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")


def _dec(value, default=Decimal("0")):
    try:
        out = Decimal(str(value))
    except Exception:
        return default
    return out if out.is_finite() else default


def size_label(pack_size_kg=None, product_size=None):
    if product_size:
        return str(product_size).strip().lower()
    size = _dec(pack_size_kg, Decimal("10"))
    if size == size.to_integral_value():
        return f"{int(size)}kg"
    return f"{size.normalize()}kg"


def active_pct(material, product_size="10kg", sale_date=None):
    """MD-set commission % for material/size on a date (Decimal).

    Exact material+size row wins; a size with no own row falls back to
    the material's 10kg row (the percentage is per pack, so it scales).
    No config at all means 0% -- never an invented default rate.
    """
    from .models import CommissionConfig
    sale_date = sale_date or date.today()
    if isinstance(sale_date, str):
        try:
            sale_date = date.fromisoformat(sale_date[:10])
        except ValueError:
            sale_date = date.today()
    material = str(material or "").strip().lower()
    size = size_label(product_size=product_size)
    for wanted in dict.fromkeys((size, "10kg")):
        cfg = (CommissionConfig.objects
               .filter(channel="sales_team", material_type=material,
                       product_size=wanted, effective_from__lte=sale_date)
               .order_by("-effective_from", "-id").first())
        if cfg is not None:
            return _dec(cfg.commission_pct)
    return Decimal("0")


def split_sale(gross, material, product_size="10kg", sale_date=None,
               pack_size_kg=None, pct_override=None):
    """Return (pct, commission_retained, expected_company_amount).

    Server-side only: client-supplied commission figures are never used.
    """
    gross = _dec(gross).quantize(CENT, rounding=ROUND_HALF_UP)
    if pack_size_kg is not None and not product_size:
        product_size = size_label(pack_size_kg=pack_size_kg)
    pct = _dec(pct_override) if pct_override is not None else active_pct(material, product_size or "10kg", sale_date)
    if pct < 0:
        pct = Decimal("0")
    if pct > 100:
        pct = Decimal("100")
    commission = (gross * pct / Decimal("100")).quantize(
        CENT, rounding=ROUND_HALF_UP)
    return pct, commission, gross - commission


def current_rates(sale_date=None):
    """Active rate per material/size for display (app sale form)."""
    from .models import CommissionConfig
    sale_date = sale_date or date.today()
    rows = {}
    for cfg in (CommissionConfig.objects.filter(channel="sales_team",
                                                effective_from__lte=sale_date)
                .order_by("effective_from", "id")):
        rows[(cfg.material_type, cfg.product_size)] = cfg
    return [{"material": m, "material_type": m, "product_size": s,
             "commission_pct": format(_dec(c.commission_pct), "f"),
             "effective_from": c.effective_from.isoformat()}
            for (m, s), c in sorted(rows.items())]
