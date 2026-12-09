from fastapi import APIRouter

router = APIRouter(tags=["recommendations"])
RELATED = {"mug": ["tee"], "tee": ["mug"]}


@router.get("/for/{sku}")
def related_products(sku: str):
    return {"sku": sku, "related": RELATED.get(sku, [])}
