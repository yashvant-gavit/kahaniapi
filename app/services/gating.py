"""Episode gating: the first N episodes of each series are free; later ones need a rewarded-ad unlock (or premium)."""
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Content, Device, EpisodeUnlock
from app.services.premium import is_premium


async def locked_ids(session: AsyncSession, device: Device, rows: list[Content]) -> set[uuid.UUID]:
    """Which of these items is locked for this device."""
    free = get_settings().free_episodes_per_series
    candidates = {c.id for c in rows if c.series_id is not None and (c.episode_no or 0) > free}
    if not candidates or await is_premium(session, device):
        return set()
    unlocked = set(
        (await session.execute(
            select(EpisodeUnlock.content_id).where(EpisodeUnlock.device_id == device.id, EpisodeUnlock.content_id.in_(candidates))
        )).scalars()
    )
    return candidates - unlocked


async def is_locked(session: AsyncSession, device: Device, content: Content) -> bool:
    return content.id in await locked_ids(session, device, [content])
