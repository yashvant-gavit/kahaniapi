from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import current_device
from app.shayaribox.api.common import http_error
from app.shayaribox.schemas import CategoryListOut, ContentType, ItemListOut, ItemPageOut, ItemSort
from app.shayaribox.services import content as svc

router = APIRouter(prefix="/v1/shayaribox", tags=["shayaribox"], dependencies=[Depends(current_device)])


@router.get("/categories", response_model=CategoryListOut)
async def categories(
    type: ContentType | None = None,
    include_adult: bool = Query(default=True, alias="includeAdult"),
    session: AsyncSession = Depends(get_session),
):
    """All active categories (small list, not paginated). 18+ ones are included by default: the app hides them itself."""
    rows = await svc.list_categories(session, type_=type, include_adult=include_adult)
    return CategoryListOut(data=rows, total=len(rows))


@router.get("/categories/{category_id}/items", response_model=ItemPageOut)
async def category_items(
    category_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50, alias="pageSize"),
    sort: ItemSort = "latest",
    session: AsyncSession = Depends(get_session),
):
    """One page of a category's items. A page past the end returns `data: []` and `hasMore: false`."""
    try:
        return await svc.category_items(session, category_id, page=page, page_size=page_size, sort=sort)
    except svc.NotFound as e:
        raise http_error(e) from e


@router.get("/items/featured", response_model=ItemListOut)
async def featured(
    limit: int = Query(default=20, ge=1, le=50),
    include_adult: bool = Query(default=True, alias="includeAdult"),
    session: AsyncSession = Depends(get_session),
):
    """Home carousel ("Aaj ki Pasand")."""
    rows = await svc.featured_items(session, limit=limit, include_adult=include_adult)
    return ItemListOut(data=rows, total=len(rows))
