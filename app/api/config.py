from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MOODS, get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import Device
from app.services.premium import is_premium
from app.services.cartoon.pipeline import ready_problems as cartoon_problems
from app.services.stylize import presets as stylize_presets
from app.services.stylize.pipeline import ready_problems as stylize_problems
from app.services.video import video_ready

router = APIRouter(prefix="/v1", tags=["config"])


@router.get("/config")
async def app_config(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Remote config. Call on app start (and after a purchase). Ad unit ids and ad frequency live here so you can
    change them without an app update; premium users get ads.enabled = false."""
    s = get_settings()
    premium = await is_premium(session, device)
    ads_on = s.ads_enabled and not premium
    ids = lambda v: [x.strip() for x in v.split(",") if x.strip()]  # noqa: E731
    return {
        "premium": premium,
        "moods": list(MOODS),
        "ads": {
            "enabled": ads_on,
            "native": {
                "enabled": ads_on,
                "first_after": s.native_ad_first_after,  # first ad sits after this many feed items
                "every": s.native_ad_every,
                "unit_android": s.admob_native_unit_android,
                "unit_ios": s.admob_native_unit_ios,
            },
            "rewarded": {
                "enabled": ads_on,
                "unit_android": s.admob_rewarded_unit_android,
                "unit_ios": s.admob_rewarded_unit_ios,
                "max_per_day": s.max_rewarded_per_day,
            },
        },
        "gating": {"free_episodes_per_series": s.free_episodes_per_series},
        "premium_products": {"subscriptions": ids(s.play_subscription_ids), "lifetime": ids(s.play_lifetime_ids)},
        "cartoon": {"enabled": not cartoon_problems(), "scenes_min": s.cartoon_scenes_min, "scenes_max": s.cartoon_scenes_max,
                    "languages": ["hi", "en"]},
        "stylize": {"enabled": not stylize_problems(), "styles": list(stylize_presets.STYLES), "image_types": ["jpg", "png", "webp"], "video_types": ["mp4", "mov"],
                    "max_image_mb": s.stylize_max_image_mb, "max_video_mb": s.stylize_max_video_mb, "max_video_seconds": s.stylize_video_max_seconds,
                    "animate_seconds": s.stylize_animate_seconds},
        "video": {"enabled": video_ready(), "seconds": s.video_seconds, "watermark": bool(s.video_watermark_text) and not premium},
    }
