"""Rewarded ads for users who are short of coins. Uses Kahani's AdMob signature check, but its own table, so an
ad watched in ShayariBox can never give Kahani credits (or the other way round)."""
import secrets
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import utcnow
from app.services.quota import _today_start_utc
from app.shayaribox.config import get_sb_settings
from app.shayaribox.models import SbAdReward, SbUser
from app.shayaribox.services import coins
from app.shayaribox.services.accounts import aware
from app.shayaribox.services.errors import ApiError


async def start(session: AsyncSession, user: SbUser) -> SbAdReward:
    s = get_sb_settings()
    if user.balance >= s.ad_max_balance:
        raise ApiError(409, "enough_coins", "Aapke paas abhi kaafi coins hain.")
    used = (await session.execute(
        select(func.count()).select_from(SbAdReward).where(
            SbAdReward.user_id == user.id,
            SbAdReward.status == "credited",
            SbAdReward.credited_at >= _today_start_utc(),
        )
    )).scalar_one()
    if used >= s.max_ads_per_day:
        raise ApiError(429, "ad_limit", "Aaj ke saare ads dekh liye. Kal phir aaiye.")
    row = SbAdReward(nonce=secrets.token_urlsafe(24), user_id=user.id, coins=s.ad_reward_coins)
    session.add(row)
    await session.commit()
    return row


async def get_reward(session: AsyncSession, user: SbUser, nonce: str) -> SbAdReward:
    q = select(SbAdReward).where(SbAdReward.nonce == nonce, SbAdReward.user_id == user.id)
    row = (await session.execute(q)).scalar_one_or_none()
    if row is None:
        raise ApiError(404, "reward_not_found", "Reward nahi mila.")
    return row


async def credit(
    session: AsyncSession, nonce: str, *, user_id: str | None, transaction_id: str, ad_unit: str | None,
    trusted: bool = False,
) -> str:
    """Pays a pending reward exactly once. Returns credited | duplicate | unknown | mismatch | rejected | expired."""
    s = get_sb_settings()
    row = (await session.execute(select(SbAdReward).where(SbAdReward.nonce == nonce))).scalar_one_or_none()
    if row is None:
        return "unknown"
    if row.status == "credited":
        return "duplicate"
    if not trusted:
        if user_id != str(row.user_id):
            return "mismatch"
        allowed = {u.strip() for u in s.admob_ad_unit_ids.split(",") if u.strip()}
        # Google signs callbacks for every AdMob account, so production must know which ad units are ours.
        if (allowed and ad_unit not in allowed) or (not allowed and get_settings().env == "prod"):
            return "rejected"
    if utcnow() - aware(row.created_at) > timedelta(minutes=s.ad_nonce_ttl_minutes):
        return "expired"
    owner, amount = row.user_id, row.coins
    try:
        claimed = (await session.execute(
            update(SbAdReward)
            .where(SbAdReward.nonce == nonce, SbAdReward.status == "pending")
            .values(status="credited", transaction_id=transaction_id, ad_unit=ad_unit, credited_at=utcnow())
            .execution_options(synchronize_session=False)
        )).rowcount
        if claimed != 1:
            await session.rollback()
            return "duplicate"
        if not await coins.post(session, owner, f"ad:{nonce}", "ad_reward", amount):
            await session.rollback()
            return "unknown"  # the account was deleted meanwhile
        await session.commit()
    except IntegrityError:  # this transaction_id already paid another reward
        await session.rollback()
        return "duplicate"
    return "credited"


async def dev_complete(session: AsyncSession, user: SbUser, nonce: str) -> None:
    """Local testing only: Google's test ads never call the SSV URL."""
    if get_settings().env == "prod" or not get_sb_settings().ad_dev_credit:
        raise ApiError(404, "not_found", "Not found")
    row = await get_reward(session, user, nonce)
    await credit(session, row.nonce, user_id=None, transaction_id=f"dev-{nonce}", ad_unit=None, trusted=True)
