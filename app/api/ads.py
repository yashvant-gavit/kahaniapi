import logging
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import AdEvent, AdReward, Content, Device, Entitlement
from app.schemas import AdEventsIn, QuotaOut
from app.services import ads, quota
from app.services.gating import is_locked

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/ads", tags=["ads"])


class StartIn(BaseModel):
    purpose: Literal["credit", "unlock"] = "credit"
    content_id: uuid.UUID | None = None  # required for purpose="unlock": the locked episode


class StartOut(BaseModel):
    nonce: str  # -> ServerSideVerificationOptions.customData
    user_id: str  # -> ServerSideVerificationOptions.userId
    rewards_left_today: int


class RewardStatusOut(BaseModel):
    status: str  # pending | credited
    purpose: str
    credits: int
    content_id: uuid.UUID | None = None  # for unlock: the episode that is now open
    quota: QuotaOut


@router.post("/rewarded/start", response_model=StartOut)
async def start(
    body: StartIn | None = None,
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    """Call right before showing a rewarded ad. Put `nonce` in customData and `user_id` in userId.

    No body (or purpose="credit") => the ad gives bonus credits. purpose="unlock" + content_id => the ad unlocks that episode."""
    body = body or StartIn()
    cid = None
    if body.purpose == "unlock":
        c = await session.get(Content, body.content_id) if body.content_id else None
        if c is None or c.series_id is None or c.status != "published":
            raise HTTPException(404, "episode not found")
        if not await is_locked(session, device, c):
            raise HTTPException(409, {"code": "not_locked", "message": "यह एपिसोड पहले से खुला है।"})
        cid = c.id
    row, left = await ads.start_reward(session, device, body.purpose, cid)
    if row is None:
        raise HTTPException(429, {"code": "reward_limit", "message": "आज के लिए इनाम वाले विज्ञापन पूरे हो गए। कल फिर आइए।"})
    await session.commit()
    return StartOut(nonce=row.nonce, user_id=str(device.id), rewards_left_today=left)


@router.get("/rewarded/{nonce}", response_model=RewardStatusOut)
async def reward_status(nonce: str, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """App polls this (every ~2s, up to ~15s) after the ad closes, until status == credited."""
    row = (await session.execute(select(AdReward).where(AdReward.nonce == nonce, AdReward.device_id == device.id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "not found")
    await session.refresh(device)
    return RewardStatusOut(status=row.status, purpose=row.purpose, credits=row.credits, content_id=row.content_id, quota=QuotaOut(**await quota.status(session, device)))


@router.post("/events", status_code=204)
async def ad_events(body: AdEventsIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Ad analytics from the app (batch, max 100): impression / click / failed / paid (AdMob onPaidEvent)."""
    for e in body.events:
        session.add(AdEvent(
            device_id=device.id, placement=e.placement, ad_format=e.format, action=e.action,
            value_micros=e.value_micros, currency=(e.currency or "").upper() or None,
        ))
    await session.commit()


@router.get("/admob/ssv", include_in_schema=False)
async def admob_ssv(request: Request, session: AsyncSession = Depends(get_session)):
    """Google calls this URL after a rewarded ad. Register it in AdMob -> ad unit -> Server-side verification.

    Always 200 for correctly signed requests (even if we did not credit), so Google doesn't retry pointlessly.
    Bad/missing signature -> 403.
    """
    params = await ads.verify_callback(request.scope.get("query_string", b""))
    if params is None:
        log.warning("AdMob SSV: invalid signature from %s", request.client.host if request.client else "?")
        raise HTTPException(403, "invalid signature")

    nonce, txn = params.get("custom_data", ""), params.get("transaction_id", "")
    if not nonce or not txn:
        log.warning("AdMob SSV: missing custom_data/transaction_id")
        return {"ok": True, "result": "ignored"}
    result = await ads.credit_by_nonce(
        session, nonce, user_id=params.get("user_id"), transaction_id=txn, ad_unit=params.get("ad_unit")
    )
    log.info("AdMob SSV nonce=%s txn=%s -> %s", nonce[:6], txn[:8], result)
    return {"ok": True, "result": result}


# --- dev helper (admin key) so the app flow can be tested locally without a public HTTPS URL ----------------------
from app.core.security import require_admin  # noqa: E402

admin_router = APIRouter(prefix="/v1/admin/ads", tags=["admin"], dependencies=[Depends(require_admin)])


@admin_router.get("/summary")
async def ads_summary(days: int = 7, session: AsyncSession = Depends(get_session)):
    """Quick ad health: events per placement/action, reported revenue, rewards credited, active premium devices."""
    from datetime import timedelta

    from sqlalchemy import func

    from app.models import utcnow

    since = utcnow() - timedelta(days=max(1, min(days, 90)))
    ev = (await session.execute(
        select(AdEvent.placement, AdEvent.ad_format, AdEvent.action, func.count(AdEvent.id))
        .where(AdEvent.created_at >= since).group_by(AdEvent.placement, AdEvent.ad_format, AdEvent.action)
    )).all()
    rev = (await session.execute(
        select(AdEvent.currency, func.sum(AdEvent.value_micros)).where(AdEvent.created_at >= since, AdEvent.action == "paid").group_by(AdEvent.currency)
    )).all()
    rewards = (await session.execute(
        select(AdReward.purpose, func.count(AdReward.id)).where(AdReward.status == "credited", AdReward.credited_at >= since).group_by(AdReward.purpose)
    )).all()
    prem = (await session.execute(
        select(func.count(Entitlement.id)).where(Entitlement.active.is_(True), (Entitlement.access_until.is_(None)) | (Entitlement.access_until > utcnow()))
    )).scalar_one()
    return {
        "days": days,
        "events": [{"placement": p, "format": f, "action": a, "count": n} for p, f, a, n in ev],
        "revenue": [{"currency": c, "amount": (v or 0) / 1_000_000} for c, v in rev],  # valueMicros -> units
        "rewards_credited": {p: n for p, n in rewards},
        "premium_active": prem,
    }


@admin_router.post("/simulate-reward")
async def simulate_reward(nonce: str, session: AsyncSession = Depends(get_session)):
    """Credit a pending nonce as if AdMob had called back. Disabled in production (ENV=prod)."""
    if get_settings().env == "prod":
        raise HTTPException(404, "not found")
    result = await ads.credit_by_nonce(session, nonce, user_id=None, transaction_id=f"sim-{nonce}", ad_unit=None)
    return {"result": result}
