from .. import settings
from .inventory import find_product


def unit_price_cents(sku: str) -> int:
    return find_product(sku).price_cents * (100 - settings.SALE_PERCENT) // 100


def product(sku: str):
    return find_product(sku)


def quote(sku: str, qty: int) -> dict:
    unit = unit_price_cents(sku)
    return {"sku": sku, "qty": qty, "unit_cents": unit, "total_cents": unit * qty, "catalog_version": settings.VERSION}
