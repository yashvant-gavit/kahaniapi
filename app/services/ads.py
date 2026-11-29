"""AdMob rewarded-ad server-side verification (SSV).

Flow:
  1. App: POST /v1/ads/rewarded/start -> {nonce, user_id}
  2. App: sets ServerSideVerificationOptions(userId=user_id, customData=nonce), shows the rewarded ad
  3. Google -> GET /v1/ads/admob/ssv?...&signature=..&key_id=..   (signed; we verify it)
  4. We credit `bonus_credits` once per nonce/transaction_id
  5. App: GET /v1/ads/rewarded/{nonce} (or /v1/generate/quota) -> sees the new credit
"""
import base64
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import AdReward, Content, Device, EpisodeUnlock, utcnow
from app.services.quota import _today_start_utc

log = logging.getLogger(__name__)

KEYS_TTL_SECONDS = 6 * 3600  # Google says: do not cache longer than 24h


class VerifierKeys:
    """Google's public keys, cached. Refetches on unknown key_id (rotation) at most once a minute."""

    def __init__(self) -> None:
        self._keys: dict[int, ec.EllipticCurvePublicKey] = {}
        self._fetched_at = 0.0

    async def _fetch(self) -> None:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(get_settings().admob_keys_url)
            r.raise_for_status()
        keys = {}
        for k in r.json()["keys"]:
            keys[int(k["keyId"])] = serialization.load_pem_public_key(k["pem"].encode())
        self._keys, self._fetched_at = keys, time.monotonic()

    async def get(self, key_id: int) -> ec.EllipticCurvePublicKey | None:
        age = time.monotonic() - self._fetched_at
        if not self._keys or age > KEYS_TTL_SECONDS or (key_id not in self._keys and age > 60):
            try:
                await self._fetch()
            except Exception:  # noqa: BLE001
                log.exception("could not fetch AdMob verifier keys")
        return self._keys.get(key_id)


_keys = VerifierKeys()


def get_key_store() -> VerifierKeys:
    return _keys


def _b64_any(s: str) -> bytes:
    """Accept URL-safe or standard base64, with or without padding."""
    s = s.replace("-", "+").replace("_", "/")
    return base64.b64decode(s + "=" * (-len(s) % 4))


async def verify_callback(raw_query: bytes, keys: VerifierKeys | None = None) -> dict[str, str] | None:
    """Return the callback's params if the signature is valid, else None.

    The signed content is the raw query string before '&signature=' — it must not be re-encoded or re-sorted.
    """
    keys = keys or get_key_store()
    marker = b"&signature="
    idx = raw_query.find(marker)
    if idx < 0:
        return None
    signed, rest = raw_query[:idx], raw_query[idx + len(marker):]
    params = {k: v[0] for k, v in parse_qs(raw_query.decode("utf-8", "replace")).items()}
    try:
        sig = _b64_any(rest.split(b"&", 1)[0].decode())
        key = await keys.get(int(params["key_id"]))
        if key is None:
            return None
        key.verify(sig, signed, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, KeyError, ValueError):
        return None
    return params


async def start_reward(
    session: AsyncSession, device: Device, purpose: str = "credit", content_id=None
) -> tuple[AdReward | None, int]:
    """Create a pending reward. Returns (row, rewards_left_today); row is None when the daily cap is reached.

    purpose="credit": +bonus_credits. purpose="unlock": unlock one locked episode (content_id)."""
    s = get_settings()
    ttl = timedelta(minutes=s.rewarded_nonce_ttl_minutes)
    now = utcnow()
    used = (
        await session.execute(
            select(func.count(AdReward.id)).where(
                AdReward.device_id == device.id,
                AdReward.created_at >= _today_start_utc(),
                (AdReward.status == "credited") | (AdReward.created_at >= now - ttl),  # credited, or still-open attempt
            )
        )
    ).scalar_one()
    left = s.max_rewarded_per_day - used
    if left <= 0:
        return None, 0
    row = AdReward(device_id=device.id, nonce=secrets.token_urlsafe(24), purpose=purpose, content_id=content_id)
    session.add(row)
    await session.flush()
    return row, left - 1


async def credit_by_nonce(
    session: AsyncSession, nonce: str, *, user_id: str | None, transaction_id: str, ad_unit: str | None
) -> str:
    """Credit a pending reward exactly once. Returns: credited | duplicate | unknown | expired | mismatch | rejected."""
    s = get_settings()
    row = (await session.execute(select(AdReward).where(AdReward.nonce == nonce).with_for_update())).scalar_one_or_none()
    if row is None:
        return "unknown"
    if row.status == "credited":
        return "duplicate"
    if user_id is not None and user_id != str(row.device_id):
        return "mismatch"
    allowed_units = {u.strip() for u in s.admob_ad_unit_ids.split(",") if u.strip()}
    if allowed_units and ad_unit not in allowed_units:
        return "rejected"
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
    if utcnow() - created > timedelta(minutes=s.rewarded_nonce_ttl_minutes):
        return "expired"

    row.status, row.transaction_id, row.ad_unit = "credited", transaction_id, ad_unit
    row.credited_at = utcnow()
    if row.purpose == "unlock" and row.content_id is not None:
        row.credits = 0
        have = (await session.execute(
            select(EpisodeUnlock.id).where(EpisodeUnlock.device_id == row.device_id, EpisodeUnlock.content_id == row.content_id)
        )).first()
        if not have:
            session.add(EpisodeUnlock(device_id=row.device_id, content_id=row.content_id))
    else:
        row.credits = s.rewarded_credits
        await session.execute(
            update(Device).where(Device.id == row.device_id).values(bonus_credits=Device.bonus_credits + s.rewarded_credits)
        )
    try:
        await session.commit()
    except IntegrityError:  # same transaction_id already used on another row
        await session.rollback()
        return "duplicate"
    return "credited"
