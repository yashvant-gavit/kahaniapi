import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import require_admin
from app.models import Content, Photo, Series
from app.schemas import AdminSeriesIn, AdminStatusIn
from app.services import photos as photos_svc, series as series_svc
from app.services.daily import generate_daily
from app.services.llm import get_llm
from app.services.streak import local_today

router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.get("/contents")
async def list_contents(
    status: str = "draft", mood: str | None = None, limit: int = Query(default=50, le=200),
    session: AsyncSession = Depends(get_session),
):
    q = select(Content).where(Content.status == status)
    if mood:
        q = q.where(Content.mood == mood)
    rows = (await session.execute(q.order_by(desc(Content.created_at)).limit(limit))).scalars()
    return [
        {"id": c.id, "type": c.type, "mood": c.mood, "title": c.title, "body": c.body, "status": c.status,
         "likes": c.likes, "views": c.views, "shares": c.shares, "daily_date": c.daily_date}
        for c in rows
    ]


@router.post("/contents/{content_id}/status")
async def set_status(content_id: uuid.UUID, body: AdminStatusIn, session: AsyncSession = Depends(get_session)):
    c = await session.get(Content, content_id)
    if not c:
        raise HTTPException(404, "not found")
    c.status = body.status
    await session.commit()
    return {"id": c.id, "status": c.status}


@router.get("/video/health")
async def video_health():
    """Does video rendering work on THIS machine? (ffmpeg, bundled fonts, Hindi shaping, a 2-second test render.)"""
    import asyncio

    from app.services.video import selftest

    return await asyncio.to_thread(selftest)


@router.get("/photos")
async def photo_library(theme: str | None = None, status: str = "active", limit: int = Query(default=50, le=200),
                        session: AsyncSession = Depends(get_session)):
    """Photo library (what backgrounds exist, with provenance). `file` is under /media/photos/ on the server's disk."""
    q = select(Photo).where(Photo.status == status)
    if theme:
        q = q.where(Photo.theme == theme)
    rows = (await session.execute(q.order_by(desc(Photo.created_at)).limit(limit))).scalars()
    return {
        **await photos_svc.library_stats(session),
        "items": [{"id": p.id, "theme": p.theme, "provider": p.provider, "kind": p.kind, "size": f"{p.width}x{p.height}",
                   "creator": p.creator_name, "source_url": p.source_url, "description": p.description, "used": p.used_count,
                   "file": p.file_name} for p in rows],
    }


@router.post("/photos/fetch")
async def photo_fetch(theme: str | None = None, count: int = Query(default=8, ge=1, le=30), session: AsyncSession = Depends(get_session)):
    """Download new photos now (one theme, or all themes). Needs PEXELS_API_KEY and/or PIXABAY_API_KEY."""
    if theme and theme not in photos_svc.THEMES:
        raise HTTPException(422, "unknown theme")
    if not photos_svc.configured_providers():
        raise HTTPException(409, "no PEXELS_API_KEY / PIXABAY_API_KEY configured")
    if theme:
        return [await photos_svc.fetch_theme(session, theme, count)]
    return await photos_svc.top_up(session)


@router.post("/photos/{photo_id}/status")
async def photo_set_status(photo_id: uuid.UUID, status: str = Query(pattern="^(active|rejected)$"),
                           session: AsyncSession = Depends(get_session)):
    """Reject a photo you do not like / that does not fit (it stops being picked; old videos are unaffected)."""
    p = await session.get(Photo, photo_id)
    if not p:
        raise HTTPException(404, "not found")
    p.status = status
    await session.commit()
    return {"id": p.id, "status": p.status}


@router.get("/cartoon/health")
async def cartoon_health():
    """Is the cartoon video pipeline ready on THIS machine? Lists exactly what is missing (keys, ffmpeg ...)."""
    from pathlib import Path

    from app.core.config import get_settings
    from app.services.cartoon import music, pipeline

    s = get_settings()
    problems = pipeline.ready_problems()
    tracks = [p for p in Path(s.music_dir).glob("*") if p.suffix.lower() in music.EXTS] if Path(s.music_dir).is_dir() else []
    return {"ready": not problems, "problems": problems, "image_provider": s.image_provider, "tts_provider": s.tts_provider,
            "runner": s.cartoon_runner, "music_tracks": len(tracks)}


@router.get("/stylize/health")
async def stylize_health():
    """Is photo/video -> cartoon ready on THIS machine? Lists exactly what is missing."""
    from app.core.config import get_settings
    from app.services.stylize import pipeline

    s = get_settings()
    problems = pipeline.ready_problems()
    return {"ready": not problems, "problems": problems, "image_provider": s.image_provider, "runner": s.stylize_runner,
            "video_key_fps": s.stylize_video_key_fps, "video_max_frames": s.stylize_video_max_frames}


@router.get("/series")
async def list_series(session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(Series).order_by(desc(Series.created_at)))).scalars()
    return [
        {"id": s.id, "title": s.title, "mood": s.mood, "status": s.status, "generated": s.generated_count,
         "total": s.total_episodes, "next_episode_date": s.next_episode_date, "followers": s.followers}
        for s in rows
    ]


@router.post("/series")
async def create_series_now(body: AdminSeriesIn, session: AsyncSession = Depends(get_session)):
    """Create a series and release episode 1 on `release_date` (default: today, so you can read it immediately)."""
    d = body.release_date or local_today("Asia/Kolkata")
    llm = get_llm()
    try:
        s = await series_svc.create_series(session, llm, body.mood, body.theme, body.total_episodes, first_date=d)
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    ep = await series_svc.generate_next_episode(session, llm, s, d)
    await session.commit()
    return {"series_id": s.id, "title": s.title, "episode1_id": ep.id if ep else None}


@router.post("/series/{series_id}/next-episode")
async def next_episode(series_id: uuid.UUID, release_date: date | None = None, session: AsyncSession = Depends(get_session)):
    s = await session.get(Series, series_id)
    if not s:
        raise HTTPException(404, "not found")
    ep = await series_svc.generate_next_episode(session, get_llm(), s, release_date or local_today("Asia/Kolkata"))
    await session.commit()
    if ep is None:
        raise HTTPException(409, "series complete or generation failed")
    return {"episode_no": ep.episode_no, "id": ep.id, "series_status": s.status}


@router.post("/series/{series_id}/status")
async def set_series_status(series_id: uuid.UUID, status: str = Query(pattern="^(active|paused)$"), session: AsyncSession = Depends(get_session)):
    s = await session.get(Series, series_id)
    if not s:
        raise HTTPException(404, "not found")
    s.status = status
    await session.commit()
    return {"id": s.id, "status": s.status}


@router.post("/daily/generate")
async def trigger_daily(for_date: date | None = None, per_mood: int | None = None, session: AsyncSession = Depends(get_session)):
    """Manually generate a day's content (same job the worker runs nightly)."""
    return await generate_daily(session, get_llm(), for_date or local_today("Asia/Kolkata"), per_mood)
