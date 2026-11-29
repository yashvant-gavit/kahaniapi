"""Resumable cartoon-video pipeline:  script -> images -> voice -> render.

Every artifact (character sheet, scene images, voice files, scene clips) is written to a private work folder, so a retry after a
failure skips everything that already exists and does not pay the image/TTS provider twice. `run_job` never raises: a failure is
stored on the job row (short error code), the quota use is refunded, and the log has the details.
"""
import asyncio
import io
import json
import logging
import shutil
import weakref
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.models import CartoonVideo, Device, Generation, utcnow
from app.services import quota
from app.services.cartoon import captions, music, render, script as script_mod
from app.services.cartoon.images import ImageError, get_image_provider, image_ready
from app.services.cartoon.tts import TTSError, Word, get_tts, tts_ready

log = logging.getLogger(__name__)
LEAD, TAIL = 0.3, 0.7  # seconds of silence before the narration starts / after it ends in every scene


class PipelineError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# ---------- paths / readiness --------------------------------------------------------------------------------------

def media_root() -> Path:
    return Path(get_settings().media_dir)


def work_dir(job_id: UUID) -> Path:
    return media_root() / "cartoon_work" / str(job_id)  # not under a mounted static folder: never public


def out_dir() -> Path:
    return media_root() / "cartoons"


def file_url(name: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/media/cartoons/{name}"


def ready_problems() -> list[str]:
    """What is missing for this feature to work right now (empty list = ready)."""
    s, out = get_settings(), []
    if not s.cartoon_enabled:
        out.append("CARTOON_ENABLED=false")
    if not render.ffmpeg_bin():
        out.append("ffmpeg not found")
    if not image_ready():
        out.append(f"image provider '{s.image_provider}' has no API key")
    if not tts_ready():
        out.append(f"tts provider '{s.tts_provider}' is not configured")
    if not s.anthropic_api_key and not _fake_llm():
        out.append("ANTHROPIC_API_KEY not set (needed for the script)")
    return out


def _fake_llm() -> bool:
    from app.services.llm import FakeLLM, get_llm

    return isinstance(get_llm(), FakeLLM)


# ---------- job state ----------------------------------------------------------------------------------------------

async def _update(job_id: UUID, **fields) -> None:
    async with get_sessionmaker()() as s:
        j = await s.get(CartoonVideo, job_id)
        if j is None:
            return
        for k, v in fields.items():
            setattr(j, k, v)
        j.updated_at = utcnow()
        await s.commit()


async def refund(session: AsyncSession, job_id: UUID) -> None:
    job = await session.get(CartoonVideo, job_id)
    device = await session.get(Device, job.device_id) if job else None
    if device is None:
        await session.execute(delete(Generation).where(Generation.kind == "cartoon", Generation.input_text == str(job_id)))
        return
    await quota.refund(session, device, "cartoon", "cartoon", str(job_id))


async def _fail(job_id: UUID, code: str) -> None:
    async with get_sessionmaker()() as s:
        j = await s.get(CartoonVideo, job_id)
        if j is None or j.status in ("ready", "failed"):
            return
        j.status, j.error, j.finished_at, j.updated_at = "failed", code, utcnow(), utcnow()
        await refund(s, job_id)
        await s.commit()


# ---------- stages -------------------------------------------------------------------------------------------------

def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def _is_image(data: bytes) -> bool:
    try:
        Image.open(io.BytesIO(data)).verify()
        return True
    except Exception:  # noqa: BLE001
        return False


async def _stage_script(job: CartoonVideo) -> script_mod.Script:
    if job.script:
        return script_mod.Script.from_json(job.script)  # resume: keep the same story and the same locked characters
    try:
        sc = await script_mod.write_script(job.topic, job.language, job.scenes_requested)
    except script_mod.ScriptError as e:
        raise PipelineError("script_failed", str(e)) from e
    except Exception as e:  # noqa: BLE001  LLM transport errors
        raise PipelineError("script_failed", type(e).__name__) from e
    await _update(job.id, script=sc.to_json(), title=sc.title, stage="images", progress=8)
    return sc


async def _stage_images(job_id: UUID, sc: script_mod.Script, work: Path) -> None:
    try:
        provider = get_image_provider()
        refs: list[bytes] = []
        if provider.supports_reference:  # one character sheet, passed with every scene: the strongest consistency tool we have
            sheet = work / "sheet.png"
            if not sheet.exists():
                try:
                    data = await provider.generate(script_mod.character_sheet_prompt(sc))
                    if _is_image(data):
                        _atomic_write(sheet, data)
                except ImageError as e:
                    log.warning("character sheet failed (%s); scenes will use text descriptions only", e)
            if sheet.exists():
                refs = [sheet.read_bytes()]
        sem, total = asyncio.Semaphore(2), len(sc.scenes)
        done = sum(1 for s in sc.scenes if (work / f"scene_{s.n}.img").exists())

        async def one(scene: script_mod.Scene) -> None:
            nonlocal done
            f = work / f"scene_{scene.n}.img"
            if f.exists() and f.stat().st_size > 0:
                return
            async with sem:
                data = await provider.generate(script_mod.scene_prompt(sc, scene, with_reference=bool(refs)), refs)
            if not _is_image(data):
                raise ImageError("provider returned an unreadable image")
            _atomic_write(f, data)
            done += 1
            await _update(job_id, progress=10 + int(50 * done / total))

        results = await asyncio.gather(*(one(s) for s in sc.scenes), return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException):
                raise r
    except ImageError as e:
        raise PipelineError("image_failed", str(e)) from e


async def _stage_voice(job_id: UUID, sc: script_mod.Script, language: str, work: Path) -> None:
    try:
        tts = get_tts()
        for i, scene in enumerate(sc.scenes):
            meta = work / f"voice_{scene.n}.json"
            if meta.exists():
                continue
            speech = await tts.synthesize(scene.narration, language)
            if not speech.audio:
                raise TTSError("empty audio")
            _atomic_write(work / f"voice_{scene.n}.{speech.ext}", speech.audio)
            _atomic_write(meta, json.dumps({"ext": speech.ext, "words": [[w.text, w.start, w.end] for w in speech.words]}).encode())
            await _update(job_id, progress=62 + int(13 * (i + 1) / len(sc.scenes)))
    except TTSError as e:
        raise PipelineError("voice_failed", str(e)) from e


def _render_scene(scene: script_mod.Scene, work: Path) -> tuple[Path, Path, float]:
    """Blocking: one scene -> (silent clip with Ken Burns + captions, audio track of the same length, seconds)."""
    s = get_settings()
    w, h = s.cartoon_width, s.cartoon_height
    meta = json.loads((work / f"voice_{scene.n}.json").read_text(encoding="utf-8"))
    voice = work / f"voice_{scene.n}.{meta['ext']}"
    dur = render.media_duration(voice)
    seconds = LEAD + dur + TAIL
    clip, audio = work / f"clip_{scene.n}.mp4", work / f"audio_{scene.n}.wav"
    if not clip.exists():
        bg = work / f"bg_{scene.n}.png"
        render.prepare_image((work / f"scene_{scene.n}.img").read_bytes(), bg, w, h)
        words = [Word(t, a, b) for t, a, b in meta["words"]]
        caps = []
        for k, c in enumerate(captions.chunks_for(words, scene.narration, dur)):
            png = work / f"cap_{scene.n}_{k}.png"
            captions.render_caption(c.text, w, h, png)
            caps.append((png, c.start + LEAD, c.end + LEAD))
        part = clip.with_suffix(".part.mp4")
        render.scene_clip(bg, scene.camera, caps, seconds, part)
        part.replace(clip)
    render.scene_audio(voice, LEAD, seconds, audio)
    return clip, audio, seconds


def _finish(job: CartoonVideo, sc: script_mod.Script, clips: list[Path], audios: list[Path], total: float, work: Path) -> tuple[Path, Path]:
    out_dir().mkdir(parents=True, exist_ok=True)
    out, thumb = out_dir() / f"{job.id}.mp4", out_dir() / f"{job.id}.jpg"
    track = music.music_for(render.ffmpeg_bin(), str(job.id), total, work) if job.music else None
    render.final_mix(clips, audios, track, total, out, work)
    Image.open(work / "bg_1.png").convert("RGB").resize((360, 640), Image.LANCZOS).save(thumb, "JPEG", quality=85)
    return out, thumb


async def _stage_render(job: CartoonVideo, sc: script_mod.Script, work: Path) -> None:
    clips, audios, total = [], [], 0.0
    try:
        for i, scene in enumerate(sc.scenes):
            clip, audio, secs = await asyncio.to_thread(_render_scene, scene, work)
            clips.append(clip)
            audios.append(audio)
            total += secs
            await _update(job.id, progress=76 + int(18 * (i + 1) / len(sc.scenes)))
        out, thumb = await asyncio.to_thread(_finish, job, sc, clips, audios, total, work)
        duration = await asyncio.to_thread(render.media_duration, out)
    except (render.RenderError, RuntimeError, OSError) as e:
        raise PipelineError("render_failed", str(e)) from e
    await _update(job.id, status="ready", stage="done", progress=100, file_name=out.name, thumb_name=thumb.name,
                  size_bytes=out.stat().st_size, duration_s=round(duration, 2), error=None, finished_at=utcnow())


# ---------- entry point --------------------------------------------------------------------------------------------

_sems: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _sems:
        _sems[loop] = asyncio.Semaphore(max(1, get_settings().cartoon_max_concurrent))
    return _sems[loop]


async def run_job(job_id: UUID) -> None:
    """Run (or resume) one job. Never raises."""
    try:
        async with _sem():
            async with get_sessionmaker()() as s:
                job = await s.get(CartoonVideo, job_id)
                if job is None or job.status not in ("queued", "running"):
                    return
                job.status, job.stage, job.attempts, job.error, job.updated_at = "running", "script", job.attempts + 1, None, utcnow()
                await s.commit()
                await s.refresh(job)
                s.expunge(job)
            problems = ready_problems()
            if problems:
                raise PipelineError("unavailable", "; ".join(problems))
            work = work_dir(job_id)
            work.mkdir(parents=True, exist_ok=True)
            if job.animation == "i2v":  # vendor hook not implemented: say so once, use the Ken Burns path
                log.warning("animation=i2v requested but no image-to-video provider is implemented; using Ken Burns")
                await _update(job_id, animation="kenburns")
            sc = await _stage_script(job)
            await _update(job_id, stage="images")
            await _stage_images(job_id, sc, work)
            await _update(job_id, stage="voice", progress=62)
            await _stage_voice(job_id, sc, job.language, work)
            await _update(job_id, stage="render", progress=76)
            await _stage_render(job, sc, work)
            shutil.rmtree(work, ignore_errors=True)  # finished: scene images are large and the script lives in the DB
    except asyncio.CancelledError:
        raise
    except PipelineError as e:
        log.error("cartoon job %s failed: %s", job_id, e)
        await _fail(job_id, e.code)
    except Exception:  # noqa: BLE001
        log.exception("cartoon job %s crashed", job_id)
        await _fail(job_id, "internal_error")


# ---------- housekeeping -------------------------------------------------------------------------------------------

async def fail_if_stale(session: AsyncSession, job: CartoonVideo) -> bool:
    """A job that stopped making progress (server restarted mid-run, worker down) is failed and refunded."""
    upd = job.updated_at if job.updated_at.tzinfo else job.updated_at.replace(tzinfo=utcnow().tzinfo)
    if job.status in ("queued", "running") and utcnow() - upd > timedelta(minutes=get_settings().cartoon_stale_minutes):
        job.status, job.error, job.finished_at = "failed", "timeout", utcnow()
        await refund(session, job.id)
        await session.commit()
        return True
    return False


async def cleanup_old(session: AsyncSession) -> dict:
    cutoff = utcnow() - timedelta(days=get_settings().cartoon_retention_days)
    rows = list((await session.execute(select(CartoonVideo).where(CartoonVideo.created_at < cutoff, CartoonVideo.status.in_(("ready", "failed"))))).scalars())
    for j in rows:
        for name in (j.file_name, j.thumb_name):
            if name:
                (out_dir() / name).unlink(missing_ok=True)
        shutil.rmtree(work_dir(j.id), ignore_errors=True)
        j.status, j.file_name, j.thumb_name = "expired", None, None
    await session.commit()
    return {"expired": len(rows)}
