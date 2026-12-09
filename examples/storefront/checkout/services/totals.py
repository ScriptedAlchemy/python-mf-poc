from catalog import pricing

from .. import settings
from ..models import OrderLine


def price_order(items):
    lines = [OrderLine(product=pricing.product(item.sku), qty=item.qty) for item in items]
    quotes = [pricing.quote(line.product.sku, line.qty) for line in lines]
    subtotal = sum(q["total_cents"] for q in quotes)
    return lines, quotes, subtotal, subtotal * settings.TAX_PERCENT // 100
