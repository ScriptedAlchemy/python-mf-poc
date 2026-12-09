from __future__ import annotations

from pydantic import BaseModel, Field

from catalog import models as catalog_models


class ItemRequest(BaseModel):
    sku: str
    qty: int = Field(gt=0)


class OrderRequest(BaseModel):
    items: list[ItemRequest] = Field(min_length=1)


class OrderLine(BaseModel):
    product: catalog_models.Product
    qty: int = Field(gt=0)
