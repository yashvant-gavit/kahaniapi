from fastapi import APIRouter, Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import require_admin
from app.shayaribox.api.common import http_error
from app.shayaribox.schemas import (
    AddedOut, CategoryIn, CategoryOut, ItemOut, ItemPatch, ItemsCreatedOut, ItemsIn, TruthDareIn,
)
from app.shayaribox.services import content as svc
from app.shayaribox.services import games as games_svc

router = APIRouter(prefix="/v1/shayaribox/admin", tags=["shayaribox-admin"], dependencies=[Depends(require_admin)])


@router.put("/categories/{category_id}", response_model=CategoryOut)
async def put_category(
    body: CategoryIn,
    category_id: str = Path(pattern=r"^[a-z0-9][a-z0-9\-]{0,63}$"),
    session: AsyncSession = Depends(get_session),
):
    """Create or update a category. `isActive: false` hides it (and its items) from the app."""
    return await svc.upsert_category(session, category_id, body)


@router.post("/items", response_model=ItemsCreatedOut, status_code=201)
async def add_items(body: ItemsIn, session: AsyncSession = Depends(get_session)):
    """Add up to 100 items. The type comes from the category. All or nothing."""
    try:
        ids = await svc.create_items(session, body.items)
    except svc.NotFound as e:
        raise http_error(e) from e
    return ItemsCreatedOut(created=len(ids), ids=ids)


@router.patch("/items/{item_id}", response_model=ItemOut)
async def patch_item(item_id: str, body: ItemPatch, session: AsyncSession = Depends(get_session)):
    """Edit an item. `status: hidden` takes it out of the app; `author` / `answer` can be set to null."""
    try:
        return await svc.patch_item(session, item_id, body)
    except svc.NotFound as e:
        raise http_error(e) from e


@router.post("/truth-dare", response_model=AddedOut, status_code=201)
async def add_truth_dare(body: TruthDareIn, session: AsyncSession = Depends(get_session)):
    """Append prompts; ones that already exist are skipped."""
    return AddedOut(added=await games_svc.add_prompts(session, body.truths, body.dares))
