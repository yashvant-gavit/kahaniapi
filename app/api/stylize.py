"""Photo / short video -> cartoon (3D, anime, comic, clay). Heavy work runs in the background; poll the job.

Privacy: the user's original and the result are NEVER on a public static URL. They are served only to the device that uploaded them
(Authorization header), are deleted after STYLIZE_RETENTION_DAYS, and can be deleted at once with DELETE /v1/stylize/jobs/{id}.
"""
import asyncio
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import Device, Generation, StylizeJob, utcnow
from app.services import moderation, quota
from app.services.photos import blocked_reason
from app.services.stylize import pipeline, presets, runner, validate

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/stylize", tags=["stylize"])

ERROR_TEXT = {
    "style_failed": "कार्टून नहीं बन पाया। कृपया दूसरी फ़ोटो या दोबारा कोशिश करें।",
    "render_failed": "वीडियो तैयार नहीं हो पाया। कृपया दोबारा कोशिश करें।",
    "input_missing": "आपकी फ़ाइल अब उपलब्ध नहीं है। कृपया दोबारा अपलोड करें।",
    "unavailable": "यह सुविधा अभी उपलब्ध नहीं है।",
    "timeout": "बनने में बहुत देर लगी। कृपया दोबारा कोशिश करें।",
    "internal_error": "कुछ गड़बड़ हो गई। कृपया दोबारा कोशिश करें।",
}
QUOTA_TEXT = {"image": "आज के फ्री फ़ोटो कार्टून पूरे हो गए। विज्ञापन देखकर और बनाएँ।", "video": "आज का फ्री वीडियो कार्टून पूरा हो गया। विज्ञापन देखकर और बनाएँ।"}


class StyleOut(BaseModel):
    key: str
    label_en: str
    label_hi: str


class JobOut(BaseModel):
    id: uuid.UUID
    kind: str  # image | video  (what was uploaded)
    style: str
    custom_prompt: str | None = None
    animate: bool
    status: str  # queued | running | ready | failed | expired
    stage: str  # queued | prepare | stylize | animate | encode | done
    progress: int  # 0..100
    frames_done: int = 0  # video jobs: key frames restyled so far
    frames_total: int = 0
    width: int
    height: int
    duration_s: float = 0.0
    original_url: str | None = None  # the "before"; needs the Authorization header
    result_url: str | None = None  # PNG for a photo job, silent MP4 for a video job (only when ready)
    result_kind: str | None = None  # image | video
    animation_url: str | None = None  # photo job with animate=true: silent MP4
    size_bytes: int = 0
    error: str | None = None
    error_message: str | None = None
    created_at: datetime


def _url(j: StylizeJob, part: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/v1/stylize/jobs/{j.id}/{part}"


def _out(j: StylizeJob) -> JobOut:
    ready = j.status == "ready"
    return JobOut(
        id=j.id, kind=j.kind, style=j.style, custom_prompt=j.custom_prompt, animate=j.animate, status=j.status, stage=j.stage, progress=j.progress,
        frames_done=j.frames_done, frames_total=j.frames_total, width=j.width, height=j.height, duration_s=j.duration_s,
        original_url=_url(j, "original") if j.status != "expired" else None,
        result_url=_url(j, "result") if ready and j.result_name else None,
        result_kind=("video" if j.kind == "video" else "image") if ready and j.result_name else None,
        animation_url=_url(j, "animation") if ready and j.animation_name else None,
        size_bytes=j.size_bytes, error=j.error, error_message=ERROR_TEXT.get(j.error or "") if j.error else None, created_at=j.created_at,
    )


def _unavailable() -> HTTPException:
    return HTTPException(503, {"code": "stylize_unavailable", "message": ERROR_TEXT["unavailable"]})


async def _charge(session: AsyncSession, device: Device, job: StylizeJob) -> None:
    group = pipeline.GROUP[job.kind]
    if not await quota.can_generate(session, device, group):
        raise HTTPException(429, {"code": "quota_exceeded", "message": QUOTA_TEXT[job.kind]})
    session.add(Generation(device_id=device.id, kind=group, input_text=str(job.id), mood="love", outcome="ok"))
    await session.flush()
    await quota.consume(session, device, group)


async def _start(session: AsyncSession, job: StylizeJob) -> None:
    try:
        await runner.start(job.id)
    except Exception:  # noqa: BLE001  only with STYLIZE_RUNNER=arq and Redis down
        log.exception("could not start stylize job %s", job.id)
        job.status, job.error = "failed", "unavailable"
        await pipeline.refund(session, job)
        await session.commit()
        raise _unavailable() from None


@router.get("/styles", response_model=list[StyleOut])
async def styles():
    return [StyleOut(key=s.key, label_en=s.label_en, label_hi=s.label_hi) for s in presets.STYLES.values()]


@router.post("/jobs", response_model=JobOut, status_code=202)
async def create(
    file: UploadFile = File(..., description="JPG/PNG/WEBP photo or MP4/MOV video (max 10 s)"),
    style: str = Form("3d_pixar"),
    custom_prompt: str | None = Form(None, max_length=presets.MAX_CUSTOM),
    animate: bool = Form(False, description="photo only: also make a 5 s silent animated MP4"),
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    """Upload -> 202 + job. Poll GET /v1/stylize/jobs/{id}; when status=ready fetch `result_url` (and `animation_url`)."""
    problems = pipeline.ready_problems()
    if problems:
        log.error("stylize unavailable: %s", "; ".join(problems))
        raise _unavailable()
    st = presets.get_style(style)
    if st is None:
        raise HTTPException(422, {"code": "bad_style", "message": f"style must be one of: {', '.join(presets.STYLES)}"})
    custom = " ".join(custom_prompt.split()) if custom_prompt else None
    if custom:
        mod = moderation.check_input(custom)
        if not mod.allowed:
            raise HTTPException(422, {"code": "support" if mod.category == "self_harm" else "blocked", "message": mod.message})
        if blocked_reason(custom, allow_people=True):  # brand / franchise / character names are not allowed in prompts
            raise HTTPException(422, {"code": "blocked", "message": "इस शब्द का इस्तेमाल नहीं हो सकता। कोई सामान्य स्टाइल लिखें।"})

    job_id = uuid.uuid4()
    path = None
    try:
        path, kind, ext, size = await validate.save_upload(file, pipeline.in_dir() / str(job_id))
        info = await asyncio.to_thread(validate.inspect, path, kind, ext, size)
        if animate and kind != "image":
            raise validate.UploadError(422, "animate_only_for_photo", "ऐनिमेशन का विकल्प सिर्फ़ फ़ोटो के लिए है।")
    except validate.UploadError as e:
        if path:
            path.unlink(missing_ok=True)
        raise HTTPException(e.status, {"code": e.code, "message": e.message}) from None
    finally:
        await file.close()

    job = StylizeJob(id=job_id, device_id=device.id, kind=info.kind, style=st.key, custom_prompt=custom, animate=animate,
                     input_name=path.name, width=info.width, height=info.height, duration_s=info.duration_s)
    session.add(job)
    try:
        await session.flush()
        await _charge(session, device, job)
        await session.commit()
    except HTTPException:
        path.unlink(missing_ok=True)  # over quota: the upload is not kept
        raise
    await _start(session, job)
    return _out(job)


@router.get("/jobs", response_model=list[JobOut])
async def my_jobs(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(StylizeJob).where(StylizeJob.device_id == device.id).order_by(desc(StylizeJob.created_at)).limit(20))).scalars()
    return [_out(j) for j in rows]


async def _mine(session: AsyncSession, device: Device, job_id: uuid.UUID) -> StylizeJob:
    j = (await session.execute(select(StylizeJob).where(StylizeJob.id == job_id, StylizeJob.device_id == device.id))).scalar_one_or_none()
    if j is None:
        raise HTTPException(404, "job not found")
    return j


@router.get("/jobs/{job_id}", response_model=JobOut)
async def status(job_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    j = await _mine(session, device, job_id)
    await pipeline.fail_if_stale(session, j)
    return _out(j)


@router.post("/jobs/{job_id}/retry", response_model=JobOut, status_code=202)
async def retry(job_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Re-run a failed job on the SAME upload. Frames that were already restyled are reused (not paid for twice)."""
    j = await _mine(session, device, job_id)
    await pipeline.fail_if_stale(session, j)
    if j.status != "failed":
        raise HTTPException(409, {"code": "not_failed", "message": "यह जॉब फेल नहीं हुआ है।"})
    if not (pipeline.in_dir() / j.input_name).is_file():
        raise HTTPException(410, {"code": "input_missing", "message": ERROR_TEXT["input_missing"]})
    if pipeline.ready_problems():
        raise _unavailable()
    await _charge(session, device, j)
    j.status, j.error, j.finished_at, j.updated_at = "queued", None, None, utcnow()
    await session.commit()
    await _start(session, j)
    return _out(j)


def _file(j: StylizeJob, folder, name: str | None, media_type: str) -> FileResponse:
    """`folder` is explicit: an uploaded clip and its result can share the same file name (<id>.mp4) in different folders."""
    if j.status == "expired" or not name:
        raise HTTPException(404, "file not available")
    path = folder / name
    if not path.is_file():
        raise HTTPException(404, "file not available")
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, no-store"})


_MIME = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "mp4": "video/mp4", "mov": "video/quicktime"}


@router.get("/jobs/{job_id}/original")
async def original(job_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    j = await _mine(session, device, job_id)
    return _file(j, pipeline.in_dir(), j.input_name, _MIME[j.input_name.rsplit(".", 1)[-1]])


@router.get("/jobs/{job_id}/result")
async def result(job_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    j = await _mine(session, device, job_id)
    if j.status != "ready":
        raise HTTPException(409, {"code": "not_ready", "message": "अभी तैयार नहीं हुआ।"})
    return _file(j, pipeline.out_dir(), j.result_name, "video/mp4" if j.kind == "video" else "image/png")


@router.get("/jobs/{job_id}/animation")
async def animation(job_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    j = await _mine(session, device, job_id)
    if j.status != "ready":
        raise HTTPException(409, {"code": "not_ready", "message": "अभी तैयार नहीं हुआ।"})
    return _file(j, pipeline.out_dir(), j.animation_name, "video/mp4")


@router.delete("/jobs/{job_id}", status_code=204)
async def delete(job_id: uuid.UUID, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Delete the original and the result now (privacy). A running job cannot be deleted."""
    j = await _mine(session, device, job_id)
    await pipeline.fail_if_stale(session, j)
    if j.status in ("queued", "running"):
        raise HTTPException(409, {"code": "running", "message": "जॉब अभी चल रहा है।"})
    pipeline.delete_files(j)
    j.status, j.result_name, j.animation_name = "expired", None, None
    await session.commit()
