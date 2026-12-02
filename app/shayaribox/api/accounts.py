from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import current_device
from app.models import Device
from app.shayaribox.models import SbUser
from app.shayaribox.schemas import (
    AccountOut, LoginIn, PasskeyIn, ProfileIn, SessionOut, SignupIn, UserOut, WalletOut,
)
from app.shayaribox.services import accounts as svc
from app.shayaribox.services import coins

router = APIRouter(prefix="/v1/shayaribox", tags=["shayaribox-account"], dependencies=[Depends(current_device)])


def utc(d: datetime) -> datetime:
    return svc.aware(d)


def wallet_out(u: SbUser) -> WalletOut:
    return WalletOut(
        balance=u.balance, streak=u.streak, best_streak=u.best_streak, played=u.played, won=u.won, lost=u.lost,
        coins_won=u.coins_won, coins_lost=u.coins_lost, can_claim_daily_bonus=coins.can_claim_bonus(u),
    )


def user_out(u: SbUser) -> UserOut:
    return UserOut(id=u.id, phone=u.phone, name=u.name, age=u.age, created_at=utc(u.created_at))


@router.post("/auth/signup", response_model=SessionOut, status_code=201)
async def signup(body: SignupIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """New account: mobile number, 4-digit passkey, name and age. Gives the welcome coins and logs in."""
    user, token = await svc.sign_up(
        session, device, phone=body.phone, passkey=body.passkey, name=body.name, age=body.age)
    return SessionOut(user=user_out(user), wallet=wallet_out(user), session_token=token)


@router.post("/auth/login", response_model=SessionOut)
async def login(body: LoginIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """5 wrong passkeys lock the account: 15 minutes, then 1 hour, then 24 hours."""
    user, token = await svc.log_in(session, device, phone=body.phone, passkey=body.passkey)
    return SessionOut(user=user_out(user), wallet=wallet_out(user), session_token=token)


@router.post("/auth/logout", status_code=204)
async def logout(
    user: SbUser = Depends(svc.current_user), device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    await svc.log_out(session, user, device)


@router.get("/me", response_model=AccountOut)
async def me(user: SbUser = Depends(svc.current_user)):
    return AccountOut(user=user_out(user), wallet=wallet_out(user))


@router.patch("/me", response_model=AccountOut)
async def update_me(
    body: ProfileIn, user: SbUser = Depends(svc.current_user), session: AsyncSession = Depends(get_session),
):
    user = await svc.rename(session, user, body.name)
    return AccountOut(user=user_out(user), wallet=wallet_out(user))


@router.post("/me/delete", status_code=204)
async def delete_me(
    body: PasskeyIn, user: SbUser = Depends(svc.current_user), session: AsyncSession = Depends(get_session),
):
    """Deletes the account and its coin history for good. Needs the passkey again."""
    await svc.delete_account(session, user.id, body.passkey)
