from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import to_out
from app.core.config import MOODS, get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import Content, Device, Event
from app.schemas import DailyOut, FeedOut
from app.services import streak
from app.services.premium import is_premium

router = APIRouter(prefix="/v1", tags=["feed"])

PUBLIC = and_(Content.status == "published", Content.source == "ai_daily")


async def _mood_affinity(session: AsyncSession, device: Device) -> dict[str, float]:
    """Bonus (0..0.1) per mood from this device's likes/shares/copies."""
    q = (
        select(Content.mood, func.count(Event.id))
        .join(Content, Content.id == Event.content_id)
        .where(Event.device_id == device.id, Event.type.in_(("like", "share", "copy")))
        .group_by(Content.mood)
    )
    rows = (await session.execute(q)).all()
    return {m: 0.1 * min(n, 10) / 10 for m, n in rows}


def _today_start_utc(tz: str) -> datetime:
    try:
        z = ZoneInfo(tz)
    except Exception:
        z = ZoneInfo("Asia/Kolkata")
    return datetime.now(z).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


async def _ad_slots(session: AsyncSession, device: Device, offset: int, n: int) -> list[int]:
    """Native ad before item i of this page when its absolute index a=offset+i satisfies
    a >= first_after and (a - first_after) % every == 0."""
    s = get_settings()
    if not s.ads_enabled or s.native_ad_every < 1 or await is_premium(session, device):
        return []
    return [i for i in range(n) if offset + i >= s.native_ad_first_after and (offset + i - s.native_ad_first_after) % s.native_ad_every == 0]


@router.get("/feed", response_model=FeedOut)
async def feed(
    mood: str | None = Query(default=None, description="romantic|sad|god|love. Empty = For You"),
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    if mood is not None and mood not in MOODS:
        raise HTTPException(422, "invalid mood")
    try:
        offset = int(cursor) if cursor else 0
    except ValueError:
        raise HTTPException(422, "invalid cursor")

    # Skip what the device viewed on earlier days. Today's ordering stays stable
    # so offset pagination doesn't skip/duplicate within a session.
    seen_before_today = (
        select(Event.id)
        .where(
            Event.device_id == device.id,
            Event.content_id == Content.id,
            Event.type == "view",
            Event.created_at < _today_start_utc(device.timezone),
        )
        .exists()
    )
    # content generated ahead for tomorrow stays hidden until its day
    today = streak.local_today(device.timezone)
    q = select(Content).where(
        PUBLIC, or_(Content.daily_date.is_(None), Content.daily_date <= today), ~seen_before_today
    )
    if mood:
        q = q.where(Content.mood == mood)
        rank = Content.score
    else:
        aff = await _mood_affinity(session, device)
        bonus = case(aff, value=Content.mood, else_=0.0) if aff else 0.0
        rank = Content.score + bonus
    q = q.order_by(desc(rank), desc(Content.id)).offset(offset).limit(limit + 1)

    rows = list((await session.execute(q)).scalars())
    has_more = len(rows) > limit
    rows = rows[:limit]
    return FeedOut(
        items=await to_out(session, device, rows),
        next_cursor=str(offset + limit) if has_more else None,
        ad_slots=await _ad_slots(session, device, offset, len(rows)),
    )


@router.get("/daily", response_model=DailyOut)
async def daily(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Today's shayari/quotes (all moods). Falls back to the latest available day."""
    today = streak.local_today(device.timezone)
    day = (
        await session.execute(select(func.max(Content.daily_date)).where(PUBLIC, Content.daily_date <= today))
    ).scalar_one_or_none()
    if day is None:
        return DailyOut(date=today, items=[])
    rows = list(
        (await session.execute(select(Content).where(PUBLIC, Content.daily_date == day).order_by(Content.mood, Content.created_at))).scalars()
    )
    return DailyOut(date=day, items=await to_out(session, device, rows))
