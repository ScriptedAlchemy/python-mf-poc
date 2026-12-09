import pydantic
from fastapi import APIRouter

router = APIRouter(tags=["reviews"])


@router.get("/")
def reviews():
    return {"pydantic": pydantic.VERSION}
