import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import visible_to
from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import Content, Device, Generation, Photo, Video, utcnow
from app.services import photos as psvc, quota, video as vsvc
from app.services.gating import is_locked
from app.services.premium import is_premium

router = APIRouter(prefix="/v1/video", tags=["video"])

STALE_AFTER = timedelta(minutes=5)  # a render stuck longer than this (server restarted mid-render) is marked failed


class RenderIn(BaseModel):
    content_id: uuid.UUID
    style: str | None = None  # see GET /v1/video/styles; default = first style of the content's mood
    background: str = "photo"  # photo | gradient. "photo" uses a stock photo from our library when one exists, else the gradient
    theme: str | None = None  # photo theme: romantic|sad|god|love|cartoon. Default = the content's mood


class VideoOut(BaseModel):
    id: uuid.UUID
    content_id: uuid.UUID
    style: str
    status: str  # queued | rendering | ready | failed | expired
    url: str | None = None  # direct .mp4 link (only when ready) -> download, then share from the app
    size_bytes: int = 0
    duration_s: int = 0
    watermark: bool = False
    background: str = "gradient"  # what was actually used: photo | gradient
    credit: str | None = None  # show this near the video in the app when background=photo (e.g. "Photo: Jane Doe / Pexels")
    credit_url: str | None = None  # link for the credit (the photo's page)
    error: str | None = None


def _out(v: Video) -> VideoOut:
    return VideoOut(
        id=v.id, content_id=v.content_id, style=v.style, status=v.status,
        url=vsvc.video_url(v.file_name) if v.status == "ready" and v.file_name else None,
        size_bytes=v.size_bytes, duration_s=v.duration_s, watermark=v.watermark,
        background="photo" if v.photo_id else "gradient", credit=v.credit, credit_url=v.credit_url,
        error="render_failed" if v.status == "failed" else None,
    )


@router.get("/themes")
async def themes(_: Device = Depends(current_device)):
    """Photo themes the app can offer. Credit line: 'Photos by Pexels / Pixabay' belongs on the app's About screen."""
    return {"themes": list(psvc.THEMES), "credits": [{"name": "Pexels", "url": "https://www.pexels.com"}, {"name": "Pixabay", "url": "https://pixabay.com"}]}


@router.get("/styles")
async def styles(_: Device = Depends(current_device)):
    return [
        {"id": s.id, "name": s.name, "mood": s.mood, "colors": [s.top, s.bottom], "text_color": s.text}
        for s in vsvc.STYLES.values()
    ]


@router.post("/render", response_model=VideoOut)
async def render(body: RenderIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Create a video status from a shayari/quote (or a short teaser of an unlocked kahani episode). Returns immediately; poll GET /v1/video/{id} until status=ready."""
    if not vsvc.video_ready():
        raise HTTPException(503, {"code": "video_unavailable", "message": "वीडियो बनाने की सुविधा अभी उपलब्ध नहीं है।"})
    if body.background not in ("photo", "gradient"):
        raise HTTPException(422, "background must be photo or gradient")
    c = (await session.execute(select(Content).where(Content.id == body.content_id, visible_to(device)))).scalar_one_or_none()
    if c is None or c.type not in ("shayari", "quote", "kahani"):
        raise HTTPException(404, "content not found")
    if c.type == "kahani" and await is_locked(session, device, c):
        raise HTTPException(403, {"code": "locked", "message": "यह एपिसोड अभी लॉक है।"})
    style = body.style or vsvc.default_style(c.mood)
    if style not in vsvc.STYLES:
        raise HTTPException(422, "unknown style")
    theme = body.theme or c.mood
    if theme not in psvc.THEMES:
        raise HTTPException(422, "unknown theme")
    wm = bool(get_settings().video_watermark_text) and not await is_premium(session, device)

    def lookup(with_photo: bool):
        q = select(Video).where(Video.device_id == device.id, Video.content_id == c.id, Video.style == style, Video.watermark == wm)
        if with_photo:  # same photo theme -> reuse; a different theme is a different video
            q = q.join(Photo, Video.photo_id == Photo.id).where(Photo.theme == theme)
        else:
            q = q.where(Video.photo_id.is_(None))
        return q

    photo: Photo | None = None
    v = None
    if body.background == "photo" and await psvc.has_photos(session, theme):
        v = (await session.execute(lookup(True))).scalars().first()
        if v is None or v.status in ("failed", "expired"):
            photo = await psvc.pick_photo(session, theme, seed=f"{c.id}:{device.id}")  # None if every file of the theme is gone
    if photo is None and v is None:  # gradient requested, library empty, or no usable photo: plain gradient video (reused)
        v = (await session.execute(lookup(False))).scalars().first()
    if v and v.status in ("queued", "rendering", "ready"):
        return _out(v)  # already made / in progress: no extra quota, no extra work

    if not await quota.can_generate(session, device, "video"):
        raise HTTPException(429, {"code": "quota_exceeded", "message": "आज के फ्री वीडियो पूरे हो गए। विज्ञापन देखकर और बनाएँ।"})
    if v is None:
        v = Video(device_id=device.id, content_id=c.id, style=style, watermark=wm)
        if photo is not None:
            photo.used_count += 1
            v.photo_id = photo.id
            v.credit, v.credit_url = psvc.credit_for(photo)
        session.add(v)
    else:  # failed / expired earlier: render again on the same row
        v.status, v.error, v.file_name, v.finished_at = "queued", None, None, None
    await session.flush()
    session.add(Generation(device_id=device.id, kind="video", input_text=str(v.id), mood=c.mood, outcome="ok", content_id=c.id))
    await session.flush()
    await quota.consume(session, device, "video")
    await session.commit()
    vsvc.spawn_render(v.id)
    return _out(v)


@router.get("/{video_id}", response_model=VideoOut)
async def get_video(video_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    v = (await session.execute(select(Video).where(Video.id == video_id, Video.device_id == device.id))).scalar_one_or_none()
    if v is None:
        raise HTTPException(404, "video not found")
    created = v.created_at if v.created_at.tzinfo else v.created_at.replace(tzinfo=utcnow().tzinfo)
    if v.status in ("queued", "rendering") and utcnow() - created > STALE_AFTER:
        v.status, v.error, v.finished_at = "failed", "timeout", utcnow()
        await session.execute(delete(Generation).where(Generation.kind == "video", Generation.input_text == str(v.id)))  # refund
        await session.commit()
    return _out(v)
