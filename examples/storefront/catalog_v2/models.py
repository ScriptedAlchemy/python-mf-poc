from __future__ import annotations

from pydantic import BaseModel, Field


class Product(BaseModel):
    sku: str
    name: str
    price_cents: int = Field(ge=0)
    tags: list[str] = []
