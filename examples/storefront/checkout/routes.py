import __federation__
import pydantic
import tabulate
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from . import settings
from .models import OrderRequest
from .services import price_order
from .services.receipt import render

router = APIRouter(tags=["checkout"])


@router.post("/orders")
def create_order(order: OrderRequest):
    lines, quotes, subtotal, tax = price_order(order.items)
    return {
        "lines": [line.model_dump() for line in lines],
        "subtotal_cents": subtotal,
        "tax_cents": tax,
        "total_cents": subtotal + tax,
        "priced_by_catalog": sorted({q["catalog_version"] for q in quotes}),
        "products_are_base_models": all(isinstance(line.product, pydantic.BaseModel) for line in lines),
    }


@router.post("/receipt", response_class=PlainTextResponse)
def receipt(order: OrderRequest):
    _, quotes, subtotal, tax = price_order(order.items)
    return render(quotes, subtotal, tax)


@router.get("/about")
def about():
    from .models import OrderLine

    return {
        "remote": "checkout",
        "version": settings.VERSION,
        "tabulate": __federation__.SHARED["tabulate"]["version"],
        "tabulate_file": tabulate.__file__,
        "models_module": OrderLine.__module__,
        "pydantic_base_model_id": id(pydantic.BaseModel),
    }
