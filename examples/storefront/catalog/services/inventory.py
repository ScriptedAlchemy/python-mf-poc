from ..models import Product

PRODUCTS = [
    Product(sku="mug", name="Federated Mug", price_cents=1200, tags=["kitchen"]),
    Product(sku="tee", name="Remote Tee", price_cents=2500, tags=["apparel"]),
    Product(sku="rack", name="Server Rack", price_cents=1_234_500, tags=["hardware"]),
]


def find_product(sku: str) -> Product:
    for product in PRODUCTS:
        if product.sku == sku:
            return product
    raise KeyError(sku)
