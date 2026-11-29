"""FCM push. Skips quietly when no Firebase credentials are configured."""
import asyncio
import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Content, Device, Series, SeriesFollow
from app.services.streak import local_today

log = logging.getLogger(__name__)
_app = None


def _firebase():
    global _app
    path = get_settings().firebase_credentials_file
    if not path:
        return None
    if _app is None:
        import firebase_admin
        from firebase_admin import credentials

        _app = firebase_admin.initialize_app(credentials.Certificate(path))
    return _app


def _send_batch(tokens: list[str], title: str, body: str, data: dict | None = None) -> list[str]:
    """Blocking. Returns tokens that FCM says are dead."""
    from firebase_admin import messaging

    msg = messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(title=title, body=body),
        data=data or {"type": "daily_shayari"},
        android=messaging.AndroidConfig(priority="high"),
    )
    resp = messaging.send_each_for_multicast(msg, app=_firebase())
    dead = []
    for tok, r in zip(tokens, resp.responses):
        if not r.success and r.exception.__class__.__name__ in ("UnregisteredError", "SenderIdMismatchError", "InvalidArgumentError"):
            dead.append(tok)
    return dead


async def send_daily_push(session: AsyncSession) -> dict:
    if _firebase() is None:
        log.info("FCM not configured; skipping daily push")
        return {"skipped": True}

    today = local_today("Asia/Kolkata")
    row = (
        await session.execute(
            select(Content).where(
                Content.status == "published", Content.source == "ai_daily", Content.daily_date == today,
                Content.type == "shayari",
            ).order_by(Content.score.desc()).limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return {"skipped": True, "reason": "no daily content"}

    body = row.body.split("\n")[0][:120]
    tokens = list(
        (await session.execute(select(Device.fcm_token).where(Device.fcm_token.is_not(None), Device.notifications_enabled.is_(True)))).scalars()
    )
    sent = 0
    for i in range(0, len(tokens), 500):
        chunk = tokens[i : i + 500]
        dead = await asyncio.to_thread(_send_batch, chunk, "आज की शायरी ✨", body)
        sent += len(chunk) - len(dead)
        if dead:
            await session.execute(update(Device).where(Device.fcm_token.in_(dead)).values(fcm_token=None))
            await session.commit()
    return {"sent": sent, "total": len(tokens)}


async def send_episode_push(session: AsyncSession) -> dict:
    """'Naya episode' push to followers of each series that released an episode today."""
    if _firebase() is None:
        return {"skipped": True}
    today = local_today("Asia/Kolkata")
    eps = (
        await session.execute(
            select(Content, Series.title).join(Series, Series.id == Content.series_id).where(
                Content.status == "published", Content.source == "ai_series", Content.daily_date == today
            )
        )
    ).all()
    sent = 0
    for ep, series_title in eps:
        tokens = list(
            (
                await session.execute(
                    select(Device.fcm_token)
                    .join(SeriesFollow, SeriesFollow.device_id == Device.id)
                    .where(SeriesFollow.series_id == ep.series_id, Device.fcm_token.is_not(None), Device.notifications_enabled.is_(True))
                )
            ).scalars()
        )
        data = {"type": "episode", "content_id": str(ep.id), "series_id": str(ep.series_id)}
        for i in range(0, len(tokens), 500):
            chunk = tokens[i : i + 500]
            dead = await asyncio.to_thread(_send_batch, chunk, series_title, f"भाग {ep.episode_no}: {ep.title}", data)
            sent += len(chunk) - len(dead)
            if dead:
                await session.execute(update(Device).where(Device.fcm_token.in_(dead)).values(fcm_token=None))
                await session.commit()
    return {"episodes": len(eps), "sent": sent}
