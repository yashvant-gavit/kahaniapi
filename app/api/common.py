import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Content, Device, Favourite, Like
from app.schemas import ContentOut
from app.services.gating import locked_ids


async def to_out(session: AsyncSession, device: Device, rows: list[Content]) -> list[ContentOut]:
    ids = [c.id for c in rows]
    liked: set[uuid.UUID] = set()
    saved: set[uuid.UUID] = set()
    if ids:
        liked = set(
            (await session.execute(select(Like.content_id).where(Like.device_id == device.id, Like.content_id.in_(ids)))).scalars()
        )
        saved = set(
            (await session.execute(select(Favourite.content_id).where(Favourite.device_id == device.id, Favourite.content_id.in_(ids)))).scalars()
        )
    locked = await locked_ids(session, device, rows)
    return [
        ContentOut(
            id=c.id, type=c.type, mood=c.mood, title=c.title, body="" if c.id in locked else c.body, likes=c.likes,
            shares=c.shares, liked=c.id in liked, saved=c.id in saved, series_id=c.series_id,
            episode_no=c.episode_no, locked=c.id in locked, created_at=c.created_at,
        )
        for c in rows
    ]


def visible_to(device: Device):
    """SQL condition: published + already released content, or the device's own private content."""
    from sqlalchemy import and_, or_

    from app.services.streak import local_today

    return or_(
        and_(Content.status == "published", or_(Content.daily_date.is_(None), Content.daily_date <= local_today(device.timezone))),
        and_(Content.status == "private", Content.owner_device_id == device.id),
    )
