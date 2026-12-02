"""Coin ledger: every change goes through post(), which moves the balance and writes the ledger row together."""
import math
from datetime import date, datetime

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.quota import IST
from app.shayaribox.config import get_sb_settings
from app.shayaribox.models import SbCoinTxn, SbGameRound, SbUser
from app.shayaribox.services import coin_rules
from app.shayaribox.services.errors import ApiError


def today_ist() -> date:
    return datetime.now(IST).date()


def can_claim_bonus(user: SbUser) -> bool:
    return user.last_bonus_on is None or user.last_bonus_on < today_ist()


def _not_enough(needed: int) -> ApiError:
    return ApiError(409, "insufficient_coins", "Coins kam hain.", needed=needed)


async def post(
    session: AsyncSession, user_id, request_id: str, kind: str, amount: int, *,
    needs: int = 0, only_if=(), values: dict | None = None, round_: SbGameRound | None = None,
) -> bool:
    """Adds `amount` (can be negative) if the balance is at least `needs` and every `only_if` condition holds.

    One conditional UPDATE, so parallel requests can never overspend. Returns False if it did not apply.
    The caller commits.
    """
    balance = (await session.execute(
        update(SbUser)
        .where(SbUser.id == user_id, SbUser.deleted_at.is_(None), SbUser.balance >= needs, *only_if)
        .values(balance=SbUser.balance + amount, **(values or {}))
        .returning(SbUser.balance)
        .execution_options(synchronize_session=False)
    )).scalar_one_or_none()
    if balance is None:
        return False
    if round_ is not None:
        session.add(round_)
        await session.flush()
    session.add(SbCoinTxn(
        user_id=user_id, request_id=request_id, kind=kind, amount=amount, balance_after=balance,
        round_id=round_.id if round_ else None,
    ))
    await session.flush()
    return True


async def _find(session: AsyncSession, user_id, request_id: str) -> SbCoinTxn | None:
    q = select(SbCoinTxn).where(SbCoinTxn.user_id == user_id, SbCoinTxn.request_id == request_id)
    return (await session.execute(q)).scalar_one_or_none()


def _conflict() -> ApiError:
    return ApiError(409, "request_conflict", "requestId was already used for a different action.")


async def claim_daily_bonus(session: AsyncSession, user: SbUser) -> SbUser:
    day = today_ist()
    ok = await post(
        session, user.id, f"daily:{day.isoformat()}", "daily_bonus", get_sb_settings().daily_bonus_coins,
        only_if=((SbUser.last_bonus_on.is_(None)) | (SbUser.last_bonus_on < day),), values={"last_bonus_on": day},
    )
    if not ok:
        raise ApiError(409, "bonus_claimed", "Aaj ka bonus mil chuka hai. Kal phir aaiye.")
    await session.commit()
    await session.refresh(user)
    return user


async def spend(session: AsyncSession, user: SbUser, *, request_id: str, purpose: str) -> SbUser:
    s = get_sb_settings()
    cost = {"love_calculator": s.love_calculator_cost, "adult_unlock": s.adult_unlock_cost}[purpose]
    key, user_id = f"app:{request_id}", user.id
    done = await _find(session, user_id, key)
    if done is None:
        try:
            if not await post(session, user_id, key, purpose, -cost, needs=cost):
                raise _not_enough(cost)
            await session.commit()
        except IntegrityError:  # the same request arrived twice at once: the other one was charged
            await session.rollback()
            done = await _find(session, user_id, key)
    if done is not None and done.kind != purpose:
        raise _conflict()
    await session.refresh(user)
    return user


async def play(
    session: AsyncSession, user: SbUser, *, request_id: str, game: str, bet: int, pick: str
) -> tuple[SbGameRound, SbUser]:
    if bet not in get_sb_settings().bets:
        raise ApiError(422, "invalid_bet", "Yeh bet allowed nahi hai.")
    if not coin_rules.is_valid_pick(game, pick):
        raise ApiError(422, "invalid_pick", "Yeh choice allowed nahi hai.")
    key, user_id = f"app:{request_id}", user.id

    done = await _find(session, user_id, key)
    round_ = None
    if done is None:
        out = coin_rules.resolve(game, pick)
        delta = out.delta(bet)
        new = SbGameRound(
            user_id=user_id, game=game, bet=bet, pick=pick, outcome=out.outcome, details=out.details,
            result=out.result, delta=delta,
        )
        values: dict = {"played": SbUser.played + 1}
        if out.result == "win":
            longer = SbUser.streak + 1
            values |= {
                "won": SbUser.won + 1, "coins_won": SbUser.coins_won + delta, "streak": longer,
                "best_streak": case((longer > SbUser.best_streak, longer), else_=SbUser.best_streak),
            }
        elif out.result == "lose":
            values |= {"lost": SbUser.lost + 1, "coins_lost": SbUser.coins_lost - delta, "streak": 0}
        try:
            if not await post(session, user_id, key, "bet", delta, needs=bet, values=values, round_=new):
                raise _not_enough(bet)
            await session.commit()
            round_ = new
        except IntegrityError:
            await session.rollback()
            done = await _find(session, user_id, key)
    if round_ is None:  # a retry: give back the round that was already played, never a new draw
        round_ = await session.get(SbGameRound, done.round_id) if done and done.round_id else None
        if round_ is None or (round_.game, round_.bet, round_.pick) != (game, bet, pick):
            raise _conflict()
    await session.refresh(user)
    return round_, user


async def history(session: AsyncSession, user: SbUser, *, page: int, page_size: int) -> dict:
    mine = SbCoinTxn.user_id == user.id
    total = (await session.execute(select(func.count()).select_from(SbCoinTxn).where(mine))).scalar_one()
    rows = (await session.execute(
        select(SbCoinTxn, SbGameRound).outerjoin(SbGameRound, SbGameRound.id == SbCoinTxn.round_id)
        .where(mine).order_by(SbCoinTxn.pk.desc()).offset((page - 1) * page_size).limit(page_size)
    )).all()
    pages = math.ceil(total / page_size)
    return {
        "rows": rows, "page": page, "page_size": page_size, "total": total, "total_pages": pages,
        "has_more": page < pages,
    }
