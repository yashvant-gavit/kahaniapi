"""Accounts: phone + 4-digit passkey, sessions, deletion."""
import asyncio
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Header
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import current_device
from app.models import Device, utcnow
from app.services.quota import _today_start_utc
from app.shayaribox.config import get_sb_settings
from app.shayaribox.models import SbAdReward, SbCoinTxn, SbGameRound, SbSession, SbUser
from app.shayaribox.services import coins
from app.shayaribox.services.errors import ApiError

_PHONE_RE = re.compile(r"(?:\+?91|0)?([6-9][0-9]{9})")  # [0-9], not \d: \d also matches Hindi digits
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
ATTEMPTS_PER_LOCK = 5
# There are only 10,000 passkeys, so each further batch of wrong tries locks the account for longer.
LOCK_STEPS = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=24))


def aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # SQLite drops the time zone


# ---- input rules ----

def normalize_phone(raw: str) -> str:
    m = _PHONE_RE.fullmatch(re.sub(r"[\s\-()]", "", raw))
    if not m:
        raise ApiError(422, "invalid_phone", "Sahi 10 digit mobile number daaliye.")
    return "+91" + m.group(1)


def check_passkey_strength(passkey: str) -> None:
    steps = {int(b) - int(a) for a, b in zip(passkey, passkey[1:])}
    if steps in ({0}, {1}, {-1}):  # 1111, 1234, 4321
        raise ApiError(422, "weak_passkey", "Yeh passkey bahut aasaan hai, koi aur chuniye.")


# ---- passkey hashing ----

def _derive(passkey: str, salt: bytes) -> bytes:
    peppered = hmac.new(get_sb_settings().passkey_pepper.encode(), passkey.encode(), hashlib.sha256).digest()
    return hashlib.scrypt(peppered, salt=salt, **_SCRYPT)


async def hash_passkey(passkey: str) -> str:
    salt = secrets.token_bytes(16)
    key = await asyncio.to_thread(_derive, passkey, salt)
    return f"scrypt1${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"


async def passkey_matches(passkey: str, stored: str) -> bool:
    _, salt, key = stored.split("$")
    got = await asyncio.to_thread(_derive, passkey, base64.b64decode(salt))
    return hmac.compare_digest(got, base64.b64decode(key))


def _require_pepper() -> None:
    if get_settings().env == "prod" and not get_sb_settings().passkey_pepper:
        raise ApiError(503, "accounts_unavailable", "Account service abhi available nahi hai.")


async def _verify_locked(session: AsyncSession, user: SbUser, passkey: str, wrong: ApiError) -> None:
    """Checks the passkey and counts failures. `user` must be loaded FOR UPDATE, so parallel guesses queue up."""
    now = utcnow()
    if user.locked_until and aware(user.locked_until) > now:
        wait = int((aware(user.locked_until) - now).total_seconds()) + 1
        raise ApiError(429, "account_locked", "Bahut baar galat passkey. Thodi der baad try karein.", retryAfterSeconds=wait)
    if await passkey_matches(passkey, user.passkey_hash or ""):
        user.failed_attempts, user.locked_until = 0, None
        return
    user.failed_attempts += 1
    if user.failed_attempts % ATTEMPTS_PER_LOCK == 0:
        step = min(user.failed_attempts // ATTEMPTS_PER_LOCK, len(LOCK_STEPS)) - 1
        user.locked_until = now + LOCK_STEPS[step]
    await session.commit()
    raise wrong


# ---- sessions ----

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _open_session(session: AsyncSession, user: SbUser, device: Device) -> str:
    """One login per device. The token works only together with this device's own token."""
    token = secrets.token_urlsafe(32)
    await session.execute(delete(SbSession).where(SbSession.device_id == device.id))
    session.add(SbSession(
        token_hash=_token_hash(token), user_id=user.id, device_id=device.id,
        expires_at=utcnow() + timedelta(days=get_sb_settings().session_days),
    ))
    return token


async def current_user(
    x_user_token: str | None = Header(default=None),
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
) -> SbUser:
    user = None
    if x_user_token:
        user = (await session.execute(
            select(SbUser).join(SbSession, SbSession.user_id == SbUser.id).where(
                SbSession.token_hash == _token_hash(x_user_token),
                SbSession.device_id == device.id,
                SbSession.expires_at > utcnow(),
                SbUser.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
    if user is None:
        raise ApiError(401, "login_required", "Pehle login karein.")
    return user


# ---- actions ----

async def sign_up(
    session: AsyncSession, device: Device, *, phone: str, passkey: str, name: str, age: int
) -> tuple[SbUser, str]:
    _require_pepper()
    s = get_sb_settings()
    phone = normalize_phone(phone)
    check_passkey_strength(passkey)
    if age < s.min_age:
        raise ApiError(403, "underage", f"Account ke liye umar {s.min_age}+ honi chahiye.")

    from_device = SbUser.signup_device_id == device.id
    today = (await session.execute(
        select(func.count()).select_from(SbUser).where(from_device, SbUser.created_at >= _today_start_utc())
    )).scalar_one()
    if today >= s.max_signups_per_device_per_day:
        raise ApiError(429, "signup_limit", "Is phone se aaj aur account nahi ban sakte. Kal try karein.")
    if (await session.execute(select(SbUser.id).where(SbUser.phone == phone))).first():
        raise ApiError(409, "phone_taken", "Is number se account pehle se hai. Login karein.")
    # Deleting an account and signing up again must not be a way to collect welcome coins.
    deleted_before = (await session.execute(
        select(SbUser.id).where(from_device, SbUser.deleted_at.is_not(None)).limit(1)
    )).first()

    user = SbUser(
        phone=phone, name=name, age=age, passkey_hash=await hash_passkey(passkey), signup_device_id=device.id,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as e:  # the same number signed up at the same moment
        await session.rollback()
        raise ApiError(409, "phone_taken", "Is number se account pehle se hai. Login karein.") from e
    if not deleted_before:
        await coins.post(session, user.id, "welcome", "welcome", s.welcome_coins)
    token = await _open_session(session, user, device)
    await session.commit()
    await session.refresh(user)
    return user, token


async def log_in(session: AsyncSession, device: Device, *, phone: str, passkey: str) -> tuple[SbUser, str]:
    _require_pepper()
    phone = normalize_phone(phone)
    wrong = ApiError(401, "invalid_credentials", "Mobile number ya passkey galat hai.")
    user = (await session.execute(select(SbUser).where(SbUser.phone == phone).with_for_update())).scalar_one_or_none()
    if user is None:
        await asyncio.to_thread(_derive, passkey, b"0" * 16)  # same time as a real check
        raise wrong
    await _verify_locked(session, user, passkey, wrong)
    token = await _open_session(session, user, device)
    await session.commit()
    return user, token


async def log_out(session: AsyncSession, user: SbUser, device: Device) -> None:
    await session.execute(delete(SbSession).where(SbSession.user_id == user.id, SbSession.device_id == device.id))
    await session.commit()


async def rename(session: AsyncSession, user: SbUser, name: str) -> SbUser:
    user.name = name
    await session.commit()
    return user


async def delete_account(session: AsyncSession, user_id, passkey: str) -> None:
    """Erases the phone number, name, age, passkey and the whole coin history."""
    user = (await session.execute(
        select(SbUser).where(SbUser.id == user_id).with_for_update().execution_options(populate_existing=True)
    )).scalar_one()
    await _verify_locked(session, user, passkey, ApiError(403, "wrong_passkey", "Passkey galat hai."))
    for table in (SbSession, SbAdReward, SbCoinTxn, SbGameRound):  # ledger before rounds (foreign key)
        await session.execute(delete(table).where(table.user_id == user_id))
    user.phone = user.age = user.passkey_hash = user.locked_until = user.last_bonus_on = None
    user.name = ""
    user.failed_attempts = user.balance = user.streak = user.best_streak = 0
    user.played = user.won = user.lost = user.coins_won = user.coins_lost = 0
    user.deleted_at = utcnow()
    await session.commit()
