"""Resumable restyle job.

image job :  prepare (clean copy, EXIF/GPS dropped, downscaled) -> ONE provider call -> result PNG  [-> silent Ken Burns MP4]
video job :  extract key frames -> restyle frame 1, then every other frame with frame 1 as a style anchor -> blend/interpolate -> silent MP4

Files: originals media/stylize_in, results media/stylize_out (both private, served only to the owner), scratch media/stylize_work/<id>
(deleted when the job ends well; kept after a failure so a retry does not pay the provider for frames it already has).
`run_job` never raises: a failure is stored as a short code, the quota is refunded, details go to the log.
"""
import asyncio
import io
import logging
import shutil
import weakref
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.models import Device, StylizeJob, utcnow
from app.services import quota
from app.services.cartoon import render as cartoon_render
from app.services.cartoon.images import ImageError, get_image_provider, image_ready
from app.services.stylize import presets, render

log = logging.getLogger(__name__)
GROUP = {"image": "stylize", "video": "stylize_video"}  # quota group == Generation.kind


class PipelineError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def media_root() -> Path:
    return Path(get_settings().media_dir)


def in_dir() -> Path:
    return media_root() / "stylize_in"


def out_dir() -> Path:
    return media_root() / "stylize_out"


def work_dir(job_id: UUID) -> Path:
    return media_root() / "stylize_work" / str(job_id)


def ready_problems() -> list[str]:
    s, out = get_settings(), []
    if not s.stylize_enabled:
        out.append("STYLIZE_ENABLED=false")
    if not cartoon_render.ffmpeg_bin():
        out.append("ffmpeg not found")
    if not image_ready():
        out.append(f"image provider '{s.image_provider}' has no API key")
    else:
        try:
            if not get_image_provider().supports_reference:
                out.append(f"image provider '{s.image_provider}' cannot take a photo as input (use IMAGE_PROVIDER=gemini)")
        except ImageError as e:
            out.append(str(e))
    return out


# ---------- job state ----------------------------------------------------------------------------------------------

async def _update(job_id: UUID, **fields) -> None:
    async with get_sessionmaker()() as s:
        j = await s.get(StylizeJob, job_id)
        if j is not None:
            for k, v in fields.items():
                setattr(j, k, v)
            j.updated_at = utcnow()
            await s.commit()


async def refund(session: AsyncSession, job: StylizeJob) -> None:
    device = await session.get(Device, job.device_id)
    if device is not None:
        await quota.refund(session, device, GROUP[job.kind], GROUP[job.kind], str(job.id))


async def _fail(job_id: UUID, code: str) -> None:
    async with get_sessionmaker()() as s:
        j = await s.get(StylizeJob, job_id)
        if j is None or j.status in ("ready", "failed", "expired"):
            return
        j.status, j.error, j.finished_at, j.updated_at = "failed", code, utcnow(), utcnow()
        await refund(s, j)
        await s.commit()


_sems: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _sems:
        _sems[loop] = asyncio.Semaphore(max(1, get_settings().stylize_max_concurrent))
    return _sems[loop]


def _atomic(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def _is_image(data: bytes) -> bool:
    try:
        Image.open(io.BytesIO(data)).verify()
        return True
    except Exception:  # noqa: BLE001
        return False


async def _restyle(prompt: str, refs: list[bytes], size: tuple[int, int]) -> Image.Image:
    """One provider call -> picture cover-cropped to `size`. A reply that is not an image counts as a provider failure."""
    try:
        data = await get_image_provider().generate(prompt, refs, aspect=render.nearest_aspect(*size))
    except ImageError as e:
        raise PipelineError("style_failed", str(e)) from e
    if not _is_image(data):
        raise PipelineError("style_failed", "provider returned something that is not an image")
    return await asyncio.to_thread(render.fit_result, data, size)


# ---------- stages -------------------------------------------------------------------------------------------------

async def _do_image(job: StylizeJob, work: Path) -> None:
    style = presets.get_style(job.style)
    if style is None:
        raise PipelineError("internal_error", f"unknown style {job.style}")
    size = render.work_size(job.width, job.height)
    src = in_dir() / job.input_name
    await _update(job.id, stage="prepare", progress=8)
    clean = await asyncio.to_thread(lambda: render.to_png(render.load_clean(src, size)))
    await _update(job.id, stage="stylize", progress=20)
    styled_path = work / "styled.png"
    if styled_path.exists():
        styled = Image.open(styled_path).convert("RGB")
    else:
        styled = await _restyle(presets.build_prompt(style, job.custom_prompt), [clean], size)
        await asyncio.to_thread(styled.save, styled_path, "PNG")
    out_dir().mkdir(parents=True, exist_ok=True)
    result = out_dir() / f"{job.id}.png"
    await asyncio.to_thread(styled.save, result, "PNG")
    fields: dict = {"result_name": result.name, "size_bytes": result.stat().st_size, "progress": 80}
    if job.animate:
        await _update(job.id, stage="animate", progress=85)
        anim = out_dir() / f"{job.id}.mp4"
        try:
            await asyncio.to_thread(render.animate_image, result, size, get_settings().stylize_animate_seconds, anim)
        except cartoon_render.RenderError as e:
            raise PipelineError("render_failed", str(e)) from e
        fields["animation_name"] = anim.name
    await _update(job.id, **fields)


async def _do_video(job: StylizeJob, work: Path) -> None:
    s, style = get_settings(), presets.get_style(job.style)
    if style is None:
        raise PipelineError("internal_error", f"unknown style {job.style}")
    size = render.work_size(job.width, job.height)
    await _update(job.id, stage="prepare", progress=5)
    fdir = work / "frames"
    frames = sorted(fdir.glob("f*.jpg")) if fdir.is_dir() else []
    if not frames:
        try:
            frames = await asyncio.to_thread(render.extract_frames, in_dir() / job.input_name, fdir)
        except cartoon_render.RenderError as e:
            raise PipelineError("render_failed", str(e)) from e
    total = len(frames)
    await _update(job.id, stage="stylize", frames_total=total, progress=10)
    sdir = work / "styled"
    sdir.mkdir(parents=True, exist_ok=True)

    def target(i: int) -> Path:
        return sdir / f"s{i + 1:03d}.png"

    async def one(i: int, anchor: bytes | None) -> None:
        if target(i).exists():
            return
        orig = await asyncio.to_thread(lambda: render.to_png(render.load_clean(frames[i], size)))
        prompt = presets.build_prompt(style, job.custom_prompt, anchored=anchor is not None)
        styled = await _restyle(prompt, [orig] + ([anchor] if anchor else []), size)
        await asyncio.to_thread(styled.save, target(i), "PNG")

    await one(0, None)  # frame 1 first: it fixes the look of the whole clip
    anchor = target(0).read_bytes()
    done = 1
    await _update(job.id, frames_done=done, progress=10 + int(75 * done / total))
    sem = asyncio.Semaphore(max(1, s.stylize_concurrency))

    async def guarded(i: int) -> None:
        nonlocal done
        async with sem:
            await one(i, anchor)
        done += 1
        await _update(job.id, frames_done=done, progress=10 + int(75 * done / total))

    results = await asyncio.gather(*(guarded(i) for i in range(1, total)), return_exceptions=True)
    errs = [r for r in results if isinstance(r, BaseException)]
    if errs:
        raise errs[0]  # finished frames stay on disk; a retry only pays for the missing ones
    await _update(job.id, frames_done=total, progress=85)  # concurrent progress writes can land out of order; this is the final truth
    if total == 1:  # keep the encoder happy: a clip needs at least two frames
        shutil.copy(target(0), sdir / "s002.png")
        total = 2
    await _update(job.id, stage="encode", progress=88)
    out_dir().mkdir(parents=True, exist_ok=True)
    result = out_dir() / f"{job.id}.mp4"
    try:
        await asyncio.to_thread(render.encode_video, sdir, total, size, result)
    except cartoon_render.RenderError as e:
        raise PipelineError("render_failed", str(e)) from e
    await _update(job.id, result_name=result.name, size_bytes=result.stat().st_size)


async def run_job(job_id: UUID) -> None:
    """Run (or resume) one job. Never raises."""
    try:
        async with _sem():
            async with get_sessionmaker()() as s:
                job = await s.get(StylizeJob, job_id)
                if job is None or job.status not in ("queued", "running"):
                    return
                job.status, job.stage, job.attempts, job.error, job.updated_at = "running", "prepare", job.attempts + 1, None, utcnow()
                await s.commit()
                await s.refresh(job)
                s.expunge(job)
            problems = ready_problems()
            if problems:
                raise PipelineError("unavailable", "; ".join(problems))
            if not (in_dir() / job.input_name).is_file():
                raise PipelineError("input_missing", job.input_name)
            work = work_dir(job_id)
            work.mkdir(parents=True, exist_ok=True)
            await (_do_video if job.kind == "video" else _do_image)(job, work)
            await _update(job_id, status="ready", stage="done", progress=100, finished_at=utcnow(), error=None)
            shutil.rmtree(work, ignore_errors=True)
    except asyncio.CancelledError:
        raise
    except PipelineError as e:
        log.error("stylize job %s failed: %s", job_id, e)
        await _fail(job_id, e.code)
    except Exception:  # noqa: BLE001
        log.exception("stylize job %s crashed", job_id)
        await _fail(job_id, "internal_error")


# ---------- housekeeping -------------------------------------------------------------------------------------------

def _utc(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=utcnow().tzinfo)


async def fail_if_stale(session: AsyncSession, job: StylizeJob) -> bool:
    if job.status in ("queued", "running") and utcnow() - _utc(job.updated_at) > timedelta(minutes=get_settings().stylize_stale_minutes):
        job.status, job.error, job.finished_at = "failed", "timeout", utcnow()
        await refund(session, job)
        await session.commit()
        return True
    return False


def delete_files(j: StylizeJob) -> None:
    (in_dir() / j.input_name).unlink(missing_ok=True)
    for n in (j.result_name, j.animation_name):
        if n:
            (out_dir() / n).unlink(missing_ok=True)
    shutil.rmtree(work_dir(j.id), ignore_errors=True)


async def cleanup_old(session: AsyncSession) -> dict:
    """Privacy: the user's original and the result are removed STYLIZE_RETENTION_DAYS after the job was created."""
    cutoff = utcnow() - timedelta(days=get_settings().stylize_retention_days)
    rows = list((await session.execute(select(StylizeJob).where(StylizeJob.created_at < cutoff, StylizeJob.status.in_(("ready", "failed"))))).scalars())
    for j in rows:
        delete_files(j)
        j.status, j.result_name, j.animation_name = "expired", None, None
    await session.commit()
    return {"expired": len(rows)}
