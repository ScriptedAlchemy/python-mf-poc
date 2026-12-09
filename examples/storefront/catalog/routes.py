import __federation__
import pydantic
import tabulate
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

import settings
from models import Product
from services import PRODUCTS, find_product
from services.pricing import unit_price_cents

router = APIRouter(tags=["catalog"])


@router.get("/products", response_model=list[Product])
def list_products():
    return PRODUCTS


@router.get("/products/{sku}", response_model=Product)
def get_product(sku: str):
    try:
        return find_product(sku)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown sku {sku}") from None


@router.get("/price-list", response_class=PlainTextResponse)
def price_list():
    rows = [[p.name, unit_price_cents(p.sku)] for p in PRODUCTS]
    return tabulate.tabulate(rows, headers=["item", "cents"], tablefmt="github")


@router.get("/about")
def about():
    return {
        "remote": "catalog",
        "version": settings.VERSION,
        "sale_percent": settings.SALE_PERCENT,
        "tabulate": __federation__.SHARED["tabulate"]["version"],
        "tabulate_file": tabulate.__file__,
        "models_module": Product.__module__,
        "pydantic_base_model_id": id(pydantic.BaseModel),
    }
