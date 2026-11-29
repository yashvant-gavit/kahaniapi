from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Device, Generation
from app.services.premium import is_premium

IST = ZoneInfo("Asia/Kolkata")

# group -> (Generation.kind values, free-limit setting, premium-limit setting)
GROUPS = {
    "shayari": (("name_shayari", "my_words"), "free_generations_per_day", "premium_generations_per_day"),
    "story": (("story",), "free_stories_per_day", "premium_stories_per_day"),
    "video": (("video",), "free_videos_per_day", "premium_videos_per_day"),
    "cartoon": (("cartoon",), "free_cartoons_per_day", "premium_cartoons_per_day"),
    "stylize": (("stylize",), "free_stylize_per_day", "premium_stylize_per_day"),
    "stylize_video": (("stylize_video",), "free_stylize_videos_per_day", "premium_stylize_videos_per_day"),
}
# group -> (limit key, left key, can-generate key) in the status dict / QuotaOut
KEYS = {
    "shayari": ("free_per_day", "free_left", "can_generate"),
    "story": ("story_free_per_day", "story_free_left", "can_generate_story"),
    "video": ("video_free_per_day", "video_free_left", "can_generate_video"),
    "cartoon": ("cartoon_free_per_day", "cartoon_free_left", "can_generate_cartoon"),
    "stylize": ("stylize_free_per_day", "stylize_free_left", "can_stylize"),
    "stylize_video": ("stylize_video_free_per_day", "stylize_video_free_left", "can_stylize_video"),
}


def _today_start_utc() -> datetime:
    now_ist = datetime.now(IST)
    return now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


async def _used(session: AsyncSession, device: Device, group: str) -> int:
    q = select(func.count(Generation.id)).where(
        Generation.device_id == device.id,
        Generation.created_at >= _today_start_utc(),
        Generation.outcome == "ok",
        Generation.kind.in_(GROUPS[group][0]),
    )
    return (await session.execute(q)).scalar_one()


def _limit(group: str, premium: bool) -> int:
    s = get_settings()
    return getattr(s, GROUPS[group][2] if premium else GROUPS[group][1])


async def status(session: AsyncSession, device: Device) -> dict:
    premium = await is_premium(session, device)
    out: dict = {"premium": premium, "bonus_credits": device.bonus_credits}
    for g, (k_limit, k_left, k_can) in KEYS.items():
        limit = _limit(g, premium)
        left = max(limit - await _used(session, device, g), 0)
        out[k_limit], out[k_left] = limit, left
        out[k_can] = left > 0 or device.bonus_credits > 0
    return out


async def can_generate(session: AsyncSession, device: Device, group: str = "shayari") -> bool:
    return (await status(session, device))[KEYS[group][2]]


async def consume(session: AsyncSession, device: Device, group: str = "shayari") -> None:
    """Call AFTER a successful generation was flushed. Free quota first, then a bonus credit."""
    premium = await is_premium(session, device)
    used = await _used(session, device, group)  # includes the one just flushed
    if used > _limit(group, premium) and device.bonus_credits > 0:
        device.bonus_credits -= 1


async def refund(session: AsyncSession, device: Device, group: str, kind: str, input_text: str) -> None:
    """Undo one charged generation: delete its row and hand back the bonus credit if it had been spent on it."""
    from sqlalchemy import delete

    premium = await is_premium(session, device)
    used = await _used(session, device, group)
    res = await session.execute(delete(Generation).where(Generation.kind == kind, Generation.input_text == input_text))
    if res.rowcount and used > _limit(group, premium):
        device.bonus_credits += 1
