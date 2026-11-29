"""Run with:  arq app.workers.worker.WorkerSettings

Cron times are in UTC. IST = UTC+5:30, so IST hour H:00 -> UTC (H-6):30.
"""
import logging
from datetime import timedelta

from arq import cron
from arq.connections import RedisSettings

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.services.daily import generate_daily
from app.services.llm import get_llm
from app.services.push import send_daily_push, send_episode_push
from app.services import premium as premium_svc
from app.services import video as video_svc
from app.services import series as series_svc
from app.services.streak import local_today

log = logging.getLogger(__name__)


async def job_generate_daily(ctx) -> dict:
    """Generates TOMORROW's content, so it's ready (and reviewable) before morning."""
    async with get_sessionmaker()() as session:
        target = local_today("Asia/Kolkata") + timedelta(days=1)
        res = await generate_daily(session, get_llm(), target)
        log.info("daily generated: %s", res)
    # series (Sonnet) in its own session/try so a failure here never loses the shayari
    try:
        async with get_sessionmaker()() as session:
            res["series"] = await series_svc.nightly(session, get_llm(), target)
            log.info("series nightly: %s", res["series"])
    except Exception:  # noqa: BLE001
        log.exception("series nightly failed")
        res["series"] = {"error": True}
    return res


async def job_send_push(ctx) -> dict:
    async with get_sessionmaker()() as session:
        res = await send_daily_push(session)
        res["episodes"] = await send_episode_push(session)
        log.info("daily push: %s", res)
        return res


async def job_refresh_premium(ctx) -> dict:
    """Daily: re-check Play subscriptions that are expiring / in grace / on hold so access follows renewals and cancels."""
    async with get_sessionmaker()() as session:
        try:
            res = await premium_svc.refresh_due(session)
        except premium_svc.PlayError as e:
            log.warning("premium refresh skipped: %s", e)
            return {"skipped": True}
        log.info("premium refresh: %s", res)
        return res


async def job_cleanup_videos(ctx) -> dict:
    async with get_sessionmaker()() as session:
        res = await video_svc.cleanup_old(session)
        log.info("video cleanup: %s", res)
        return res


async def job_refresh_photos(ctx) -> list:
    """A few new stock photos per theme into our own library (no-op without PEXELS_API_KEY / PIXABAY_API_KEY)."""
    from app.services import photos as photos_svc

    if not photos_svc.configured_providers():
        return []
    async with get_sessionmaker()() as session:
        res = await photos_svc.top_up(session)
        log.info("photo top-up: %s", res)
        return res


async def job_prepare_news(ctx) -> dict:
    """Morning: build today's top-5 cards for the home feed (so users never wait), and delete old card images."""
    from app.services import news as news_svc

    async with get_sessionmaker()() as session:
        cleaned = await news_svc.cleanup_old(session)
    if not get_settings().gnews_api_key:
        return {"skipped": "no GNEWS_API_KEY", **cleaned}
    try:
        cards = await news_svc.trending_cards("general", "portrait", 5)
    except news_svc.NewsError as e:
        log.warning("news prepare failed: %s", e)
        return {"error": e.code, **cleaned}
    log.info("news prepared: %d cards", len(cards))
    return {"cards": len(cards), **cleaned}


async def job_render_cartoon(ctx, job_id: str) -> None:
    """One cartoon video (script -> images -> voice -> render). Resumable: a retry reuses every file that already exists."""
    from uuid import UUID

    from app.services.cartoon.pipeline import run_job

    await run_job(UUID(job_id))


async def job_cleanup_cartoons(ctx) -> dict:
    from app.services.cartoon import pipeline

    async with get_sessionmaker()() as session:
        res = await pipeline.cleanup_old(session)
        log.info("cartoon cleanup: %s", res)
        return res


async def job_stylize(ctx, job_id: str) -> None:
    """One photo/video -> cartoon restyle. Resumable: a retry reuses every frame that is already on disk."""
    from uuid import UUID

    from app.services.stylize.pipeline import run_job

    await run_job(UUID(job_id))


async def job_cleanup_stylize(ctx) -> dict:
    from app.services.stylize import pipeline

    async with get_sessionmaker()() as session:
        res = await pipeline.cleanup_old(session)
        log.info("stylize cleanup: %s", res)
        return res


def _utc_from_ist(hour_ist: int) -> tuple[int, int]:
    total = (hour_ist * 60 - 330) % (24 * 60)
    return total // 60, total % 60


_gh, _gm = _utc_from_ist(get_settings().daily_generate_hour_ist)
_ph, _pm = _utc_from_ist(get_settings().daily_push_hour_ist)
_rh, _rm = _utc_from_ist(3)  # premium refresh at 03:00 IST
_ch, _cm = _utc_from_ist(4)  # video cleanup at 04:00 IST
_kh, _km = _utc_from_ist(5)  # cartoon cleanup at 05:00 IST (cheaper to keep apart from the video cleanup)
_sh, _sm = _utc_from_ist(6)  # stylize upload/result cleanup at 06:00 IST
_fh, _fm = _utc_from_ist(5)  # stock photo top-up at 05:00 IST
_nh, _nm = _utc_from_ist(7)  # news cards at 07:00 IST (before the 08:00 push)


class WorkerSettings:
    functions = [job_generate_daily, job_send_push, job_refresh_premium, job_cleanup_videos, job_refresh_photos, job_prepare_news, job_render_cartoon, job_cleanup_cartoons, job_stylize, job_cleanup_stylize]
    cron_jobs = [
        cron(job_generate_daily, hour={_gh}, minute={_gm}, run_at_startup=False),
        cron(job_send_push, hour={_ph}, minute={_pm}, run_at_startup=False),
        cron(job_refresh_premium, hour={_rh}, minute={_rm}, run_at_startup=False),
        cron(job_cleanup_videos, hour={_ch}, minute={_cm}, run_at_startup=False),
        cron(job_refresh_photos, hour={_fh}, minute={_fm}, run_at_startup=False),
        cron(job_prepare_news, hour={_nh}, minute={_nm}, run_at_startup=False),
        cron(job_cleanup_cartoons, hour={_kh}, minute={_km}, run_at_startup=False),
        cron(job_cleanup_stylize, hour={_sh}, minute={_sm}, run_at_startup=False),
    ]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    job_timeout = 1800  # Sonnet episodes are slow; the default 300s is too short
    max_tries = 1  # don't auto-retry: a retry would generate a second batch of content
