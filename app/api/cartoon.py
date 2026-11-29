import logging
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import CartoonVideo, Device, Generation, utcnow
from app.services import moderation, quota
from app.services.cartoon import pipeline, runner

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/cartoon", tags=["cartoon"])

ERROR_TEXT = {  # stored error code -> message for the user
    "script_failed": "कहानी नहीं बन पाई। कृपया दूसरा विषय या दोबारा कोशिश करें।",
    "image_failed": "तस्वीरें नहीं बन पाईं। कृपया दोबारा कोशिश करें।",
    "voice_failed": "आवाज़ नहीं बन पाई। कृपया दोबारा कोशिश करें।",
    "render_failed": "वीडियो तैयार नहीं हो पाया। कृपया दोबारा कोशिश करें।",
    "unavailable": "यह सुविधा अभी उपलब्ध नहीं है।",
    "timeout": "वीडियो बनने में बहुत देर लगी। कृपया दोबारा कोशिश करें।",
    "internal_error": "कुछ गड़बड़ हो गई। कृपया दोबारा कोशिश करें।",
}


class CartoonIn(BaseModel):
    topic: str = Field(min_length=5, max_length=300)  # story idea, e.g. "दो दोस्त और एक खोई हुई तितली"
    language: Literal["hi", "en"] = "hi"
    scenes: int = Field(default=5, ge=4, le=6)
    music: bool = True
    animation: Literal["kenburns", "i2v"] | None = None  # None = server default; i2v is a vendor hook that falls back to kenburns

    @field_validator("topic")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) < 5:
            raise ValueError("topic too short")
        return v


class SceneOut(BaseModel):
    n: int
    narration: str
    camera: str


class CartoonOut(BaseModel):
    id: uuid.UUID
    status: str  # queued | running | ready | failed | expired
    stage: str  # queued | script | images | voice | render | done
    progress: int  # 0..100
    title: str | None = None
    topic: str
    language: str
    animation: str
    music: bool
    scenes: list[SceneOut] = []  # appears once the script is written
    video_url: str | None = None  # direct .mp4 (only when ready)
    thumbnail_url: str | None = None
    size_bytes: int = 0
    duration_s: float = 0.0
    error: str | None = None  # machine code, e.g. image_failed
    error_message: str | None = None  # Hindi text to show
    created_at: datetime


def _out(j: CartoonVideo) -> CartoonOut:
    scenes = [SceneOut(n=s["n"], narration=s["narration"], camera=s["camera"]) for s in (j.script or {}).get("scenes", [])]
    ready = j.status == "ready" and j.file_name
    return CartoonOut(
        id=j.id, status=j.status, stage=j.stage, progress=j.progress, title=j.title, topic=j.topic, language=j.language,
        animation=j.animation, music=j.music, scenes=scenes,
        video_url=pipeline.file_url(j.file_name) if ready else None, thumbnail_url=pipeline.file_url(j.thumb_name) if ready and j.thumb_name else None,
        size_bytes=j.size_bytes, duration_s=j.duration_s, error=j.error, error_message=ERROR_TEXT.get(j.error or "") if j.error else None,
        created_at=j.created_at,
    )


async def _start(session: AsyncSession, job: CartoonVideo) -> None:
    try:
        await runner.start(job.id)
    except Exception:  # noqa: BLE001  only reachable with CARTOON_RUNNER=arq and Redis down
        log.exception("could not start cartoon job %s", job.id)
        job.status, job.error = "failed", "unavailable"
        await pipeline.refund(session, job.id)
        await session.commit()
        raise HTTPException(503, {"code": "cartoon_unavailable", "message": ERROR_TEXT["unavailable"]}) from None


async def _charge(session: AsyncSession, device: Device, job: CartoonVideo) -> None:
    if not await quota.can_generate(session, device, "cartoon"):
        raise HTTPException(429, {"code": "quota_exceeded", "message": "आज के फ्री कार्टून वीडियो पूरे हो गए। विज्ञापन देखकर और बनाएँ।"})
    session.add(Generation(device_id=device.id, kind="cartoon", input_text=str(job.id), mood="love", outcome="ok"))
    await session.flush()
    await quota.consume(session, device, "cartoon")


@router.post("/videos", response_model=CartoonOut, status_code=202)
async def create(body: CartoonIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Start a cartoon story video. Returns at once (202); poll GET /v1/cartoon/videos/{id} until status=ready, then download `video_url`."""
    problems = pipeline.ready_problems()
    if problems:
        log.error("cartoon unavailable: %s", "; ".join(problems))  # details for the operator (also GET /v1/admin/cartoon/health), not the user
        raise HTTPException(503, {"code": "cartoon_unavailable", "message": ERROR_TEXT["unavailable"]})
    s = get_settings()
    if not s.cartoon_scenes_min <= body.scenes <= s.cartoon_scenes_max:
        raise HTTPException(422, f"scenes must be between {s.cartoon_scenes_min} and {s.cartoon_scenes_max}")
    mod = moderation.check_input(body.topic)
    if not mod.allowed:  # self-harm gets the support message, everything else a plain refusal
        raise HTTPException(422, {"code": "support" if mod.category == "self_harm" else "blocked", "message": mod.message})

    job = CartoonVideo(device_id=device.id, topic=body.topic, language=body.language, scenes_requested=body.scenes, music=body.music,
                       animation=body.animation or s.cartoon_animation)
    session.add(job)
    await session.flush()
    await _charge(session, device, job)
    await session.commit()
    await _start(session, job)
    return _out(job)


@router.get("/videos", response_model=list[CartoonOut])
async def my_videos(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(CartoonVideo).where(CartoonVideo.device_id == device.id).order_by(desc(CartoonVideo.created_at)).limit(20))).scalars()
    return [_out(j) for j in rows]


async def _mine(session: AsyncSession, device: Device, video_id: uuid.UUID) -> CartoonVideo:
    j = (await session.execute(select(CartoonVideo).where(CartoonVideo.id == video_id, CartoonVideo.device_id == device.id))).scalar_one_or_none()
    if j is None:
        raise HTTPException(404, "video not found")
    return j


@router.get("/videos/{video_id}", response_model=CartoonOut)
async def status(video_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    j = await _mine(session, device, video_id)
    await pipeline.fail_if_stale(session, j)
    return _out(j)


@router.post("/videos/{video_id}/retry", response_model=CartoonOut, status_code=202)
async def retry(video_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Re-run a failed video. Everything that already exists (script, images, voice) is reused, so the providers are not paid twice."""
    j = await _mine(session, device, video_id)
    await pipeline.fail_if_stale(session, j)
    if j.status != "failed":
        raise HTTPException(409, {"code": "not_failed", "message": "यह वीडियो फेल नहीं हुआ है।"})
    problems = pipeline.ready_problems()
    if problems:
        log.error("cartoon unavailable: %s", "; ".join(problems))
        raise HTTPException(503, {"code": "cartoon_unavailable", "message": ERROR_TEXT["unavailable"]})
    await _charge(session, device, j)  # the failed run was refunded, so the retry is charged again
    j.status, j.error, j.finished_at = "queued", None, None
    j.updated_at = utcnow()
    await session.commit()
    await _start(session, j)
    return _out(j)
