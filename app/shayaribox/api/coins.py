import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import current_device
from app.services.ads import verify_callback
from app.shayaribox.api.accounts import utc, wallet_out
from app.shayaribox.config import get_sb_settings
from app.shayaribox.models import SbGameRound, SbUser
from app.shayaribox.schemas import (
    AdStartOut, AdStatusOut, CoinConfigOut, PlayIn, PlayOut, RoundOut, SpendIn, TxnOut, TxnPageOut, WalletOut,
)
from app.shayaribox.services import coin_ads, coin_rules
from app.shayaribox.services import coins as svc
from app.shayaribox.services.accounts import current_user

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/shayaribox", tags=["shayaribox-coins"], dependencies=[Depends(current_device)])
# Google calls this one, so it has no device token; the signature is the authentication.
public_router = APIRouter(prefix="/v1/shayaribox", tags=["shayaribox-coins"])


def round_out(r: SbGameRound) -> RoundOut:
    return RoundOut(
        id=r.id, game=r.game, bet=r.bet, pick=r.pick, outcome=r.outcome, details=r.details, result=r.result,
        delta=r.delta, played_at=utc(r.played_at),
    )


@router.get("/coins/config", response_model=CoinConfigOut)
async def coin_config():
    """Prices, rewards and payouts. No login needed."""
    s = get_sb_settings()
    return CoinConfigOut(
        welcome_coins=s.welcome_coins, daily_bonus_coins=s.daily_bonus_coins, ad_reward_coins=s.ad_reward_coins,
        love_calculator_cost=s.love_calculator_cost, adult_unlock_cost=s.adult_unlock_cost, bets=s.bets,
        min_age=s.min_age, games=coin_rules.GAMES,
    )


@router.get("/wallet/transactions", response_model=TxnPageOut)
async def transactions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50, alias="pageSize"),
    user: SbUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Full coin history, newest first. Bets include the round: stake, pick, result and time."""
    h = await svc.history(session, user, page=page, page_size=page_size)
    data = [
        TxnOut(id=t.pk, kind=t.kind, amount=t.amount, balance_after=t.balance_after, created_at=utc(t.created_at),
               round=round_out(r) if r else None)
        for t, r in h.pop("rows")
    ]
    return TxnPageOut(data=data, **h)


@router.post("/wallet/daily-bonus", response_model=WalletOut)
async def daily_bonus(user: SbUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """Once per IST day."""
    return wallet_out(await svc.claim_daily_bonus(session, user))


@router.post("/wallet/spend", response_model=WalletOut)
async def spend(body: SpendIn, user: SbUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """Pays for a feature; the server decides the price. Retrying with the same requestId charges only once."""
    return wallet_out(await svc.spend(session, user, request_id=body.request_id, purpose=body.purpose))


@router.post("/games/rounds", response_model=PlayOut)
async def play(body: PlayIn, user: SbUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """Plays one bet. The server draws the result. The same requestId always returns the same round."""
    r, user = await svc.play(
        session, user, request_id=body.request_id, game=body.game, bet=body.bet, pick=body.pick)
    return PlayOut(round=round_out(r), wallet=wallet_out(user))


@router.post("/ads/rewarded/start", response_model=AdStartOut)
async def ad_start(user: SbUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """Call before showing a rewarded ad. Only for users who are short of coins."""
    row = await coin_ads.start(session, user)
    return AdStartOut(nonce=row.nonce, user_id=str(user.id), coins=row.coins)


async def _ad_status(session: AsyncSession, user: SbUser, nonce: str) -> AdStatusOut:
    row = await coin_ads.get_reward(session, user, nonce)
    await session.refresh(row)
    await session.refresh(user)
    return AdStatusOut(status=row.status, coins=row.coins, wallet=wallet_out(user))


@router.get("/ads/rewarded/{nonce}", response_model=AdStatusOut)
async def ad_status(nonce: str, user: SbUser = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """The app polls this after the ad until status is `credited`."""
    return await _ad_status(session, user, nonce)


@router.post("/ads/rewarded/{nonce}/dev-complete", response_model=AdStatusOut)
async def ad_dev_complete(
    nonce: str, user: SbUser = Depends(current_user), session: AsyncSession = Depends(get_session),
):
    """Local testing with Google's test ads. 404 unless SB_AD_DEV_CREDIT=true, and always 404 when ENV=prod."""
    await coin_ads.dev_complete(session, user, nonce)
    return await _ad_status(session, user, nonce)


@public_router.get("/ads/admob/ssv", include_in_schema=False)
async def admob_ssv(request: Request, session: AsyncSession = Depends(get_session)):
    """Server-side verification URL for the ShayariBox rewarded ad unit (set it in AdMob)."""
    params = await verify_callback(request.scope.get("query_string", b""))
    if params is None:
        log.warning("ShayariBox SSV: invalid signature")
        raise HTTPException(403, "invalid signature")
    nonce, txn = params.get("custom_data", ""), params.get("transaction_id", "")
    if not nonce or not txn:
        return {"ok": True, "result": "ignored"}
    result = await coin_ads.credit(
        session, nonce, user_id=params.get("user_id"), transaction_id=txn, ad_unit=params.get("ad_unit"))
    log.info("ShayariBox SSV nonce=%s -> %s", nonce[:6], result)
    return {"ok": True, "result": result}
