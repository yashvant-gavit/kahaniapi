import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import to_out, visible_to
from app.core.db import get_session
from app.core.security import current_device
from app.models import Content, Device, Favourite
from app.schemas import FeedOut

router = APIRouter(prefix="/v1/favourites", tags=["favourites"])


@router.get("", response_model=FeedOut)
async def list_favourites(
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    offset = int(cursor) if cursor and cursor.isdigit() else 0
    q = (
        select(Content)
        .join(Favourite, Favourite.content_id == Content.id)
        .where(Favourite.device_id == device.id)
        .order_by(desc(Favourite.id))
        .offset(offset)
        .limit(limit + 1)
    )
    rows = list((await session.execute(q)).scalars())
    more = len(rows) > limit
    return FeedOut(items=await to_out(session, device, rows[:limit]), next_cursor=str(offset + limit) if more else None)


@router.put("/{content_id}", status_code=204)
async def add(content_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    ok = (await session.execute(select(Content.id).where(Content.id == content_id, visible_to(device)))).first()
    if not ok:
        raise HTTPException(404, "content not found")
    exists = (
        await session.execute(select(Favourite.id).where(Favourite.device_id == device.id, Favourite.content_id == content_id))
    ).first()
    if not exists:
        session.add(Favourite(device_id=device.id, content_id=content_id))
        await session.commit()


@router.delete("/{content_id}", status_code=204)
async def remove(content_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    await session.execute(delete(Favourite).where(Favourite.device_id == device.id, Favourite.content_id == content_id))
    await session.commit()
