import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, delete, desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import to_out
from app.core.config import MOODS
from app.core.db import get_session
from app.core.security import current_device
from app.models import Content, Device, Series, SeriesFollow
from app.schemas import ContentOut, EpisodeBrief, ProgressIn, SeriesOut
from app.services.gating import is_locked, locked_ids
from app.services.streak import local_today

router = APIRouter(prefix="/v1", tags=["series"])


def _released(today):
    """Episodes a reader may open: published and already released."""
    return and_(Content.series_id.is_not(None), Content.status == "published", Content.daily_date <= today)


async def _follow_map(session: AsyncSession, device: Device, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = await session.execute(
        select(SeriesFollow.series_id, SeriesFollow.last_read_episode).where(
            SeriesFollow.device_id == device.id, SeriesFollow.series_id.in_(ids)
        )
    )
    return {sid: lr for sid, lr in rows}


def _out(s: Series, released: int, follows: dict, with_characters: bool = False) -> SeriesOut:
    return SeriesOut(
        id=s.id, title=s.title, synopsis=s.synopsis, mood=s.mood, total_episodes=s.total_episodes,
        released=released, is_complete=released >= s.total_episodes, followers=s.followers,
        following=s.id in follows, last_read_episode=follows.get(s.id, 0),
        characters=s.bible.get("characters") if with_characters else None,
    )


@router.get("/series", response_model=list[SeriesOut])
async def list_series(
    mood: str | None = None,
    following: bool = False,
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    if mood is not None and mood not in MOODS:
        raise HTTPException(422, "invalid mood")
    offset = int(cursor) if cursor and cursor.isdigit() else 0
    today = local_today(device.timezone)
    rel = (
        select(Content.series_id.label("sid"), func.count(Content.id).label("n"))
        .where(_released(today)).group_by(Content.series_id).subquery()
    )
    q = select(Series, rel.c.n).join(rel, rel.c.sid == Series.id).where(Series.status.in_(("active", "completed")))
    if mood:
        q = q.where(Series.mood == mood)
    if following:
        q = q.join(SeriesFollow, and_(SeriesFollow.series_id == Series.id, SeriesFollow.device_id == device.id))
    rows = (await session.execute(q.order_by(desc(Series.created_at), Series.id).offset(offset).limit(limit))).all()
    follows = await _follow_map(session, device, [s.id for s, _ in rows])
    return [_out(s, n, follows) for s, n in rows]


async def _get_visible_series(session: AsyncSession, device: Device, series_id: uuid.UUID) -> tuple[Series, int]:
    s = await session.get(Series, series_id)
    if not s or s.status not in ("active", "completed"):
        raise HTTPException(404, "series not found")
    n = (await session.execute(select(func.count(Content.id)).where(Content.series_id == s.id, _released(local_today(device.timezone))))).scalar_one()
    if n == 0:
        raise HTTPException(404, "series not found")
    return s, n


@router.get("/series/{series_id}", response_model=SeriesOut)
async def get_series(series_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    s, n = await _get_visible_series(session, device, series_id)
    return _out(s, n, await _follow_map(session, device, [s.id]), with_characters=True)


@router.get("/series/{series_id}/episodes", response_model=list[EpisodeBrief])
async def list_episodes(series_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    s, _ = await _get_visible_series(session, device, series_id)
    last_read = (await _follow_map(session, device, [s.id])).get(s.id, 0)
    rows = list(
        (await session.execute(
            select(Content).where(Content.series_id == s.id, _released(local_today(device.timezone))).order_by(Content.episode_no)
        )).scalars()
    )
    locked = await locked_ids(session, device, rows)
    return [
        EpisodeBrief(
            id=c.id, episode_no=c.episode_no, title=c.title, summary=(c.meta or {}).get("summary"),
            read=c.episode_no <= last_read, locked=c.id in locked,
        )
        for c in rows
    ]


@router.put("/series/{series_id}/follow", status_code=204)
async def follow(series_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    s, _ = await _get_visible_series(session, device, series_id)
    exists = (await session.execute(select(SeriesFollow.id).where(SeriesFollow.device_id == device.id, SeriesFollow.series_id == s.id))).first()
    if not exists:
        session.add(SeriesFollow(device_id=device.id, series_id=s.id))
        await session.execute(update(Series).where(Series.id == s.id).values(followers=Series.followers + 1))
        await session.commit()


@router.delete("/series/{series_id}/follow", status_code=204)
async def unfollow(series_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    res = await session.execute(delete(SeriesFollow).where(SeriesFollow.device_id == device.id, SeriesFollow.series_id == series_id))
    if res.rowcount:
        await session.execute(update(Series).where(Series.id == series_id, Series.followers > 0).values(followers=Series.followers - 1))
    await session.commit()


@router.post("/series/{series_id}/progress", status_code=204)
async def progress(series_id: uuid.UUID, body: ProgressIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Mark an episode as read. Auto-follows the series so the reader gets 'new episode' pushes."""
    s, n = await _get_visible_series(session, device, series_id)
    if body.episode_no > n:
        raise HTTPException(422, "episode not released")
    ep = (await session.execute(select(Content).where(Content.series_id == s.id, Content.episode_no == body.episode_no))).scalar_one()
    if await is_locked(session, device, ep):
        raise HTTPException(403, {"code": "episode_locked", "message": "यह एपिसोड अभी लॉक है।"})
    f = (await session.execute(select(SeriesFollow).where(SeriesFollow.device_id == device.id, SeriesFollow.series_id == s.id))).scalar_one_or_none()
    if f is None:
        f = SeriesFollow(device_id=device.id, series_id=s.id, last_read_episode=body.episode_no)
        session.add(f)
        await session.execute(update(Series).where(Series.id == s.id).values(followers=Series.followers + 1))
    else:
        f.last_read_episode = max(f.last_read_episode, body.episode_no)
    await session.commit()


@router.get("/content/{content_id}", response_model=ContentOut)
async def get_content(content_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Full text of one item (episode, own story, shayari). Used for push deep-links and the reader screen."""
    c = await session.get(Content, content_id)
    today = local_today(device.timezone)
    ok = c is not None and (
        (c.status == "published" and (c.daily_date is None or c.daily_date <= today))
        or (c.status == "private" and c.owner_device_id == device.id)
    )
    if not ok:
        raise HTTPException(404, "content not found")
    return (await to_out(session, device, [c]))[0]
