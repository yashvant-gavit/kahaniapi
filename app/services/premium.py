"""Ad-free premium via Google Play Billing (subscriptions v2 + one-time "lifetime" product).

Flow: app buys with BillingClient -> sends purchase token to POST /v1/premium/verify -> we ask Google Play
(androidpublisher API, service account) -> store an Entitlement -> acknowledge the purchase.
A daily worker job re-checks subscriptions so renewals/cancellations are picked up.
"""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Device, Entitlement, utcnow

log = logging.getLogger(__name__)

API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"
# States where Google says the user still has (or may have) access. IN_GRACE_PERIOD keeps access for a short
# period by *our* policy (Google's reference does not say); ON_HOLD / PAUSED / EXPIRED / PENDING do not.
SUB_ACTIVE = {"SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_CANCELED"}
SUB_GRACE = "SUBSCRIPTION_STATE_IN_GRACE_PERIOD"
SUB_RECOVERABLE = {SUB_GRACE, "SUBSCRIPTION_STATE_ON_HOLD", "SUBSCRIPTION_STATE_PAUSED", "SUBSCRIPTION_STATE_PENDING"}


class PlayError(Exception):
    """Google Play could not be reached / we are not authorised (NOT 'invalid purchase')."""


class InvalidPurchase(Exception):
    pass


class UnknownProduct(Exception):
    pass


@dataclass
class PlayPurchase:
    product_id: str
    kind: str  # subscription | lifetime
    state: str
    active: bool
    access_until: datetime | None
    auto_renewing: bool = False
    order_id: str | None = None
    test: bool = False
    needs_ack: bool = False


class PlayVerifier(Protocol):
    async def verify(self, product_id: str, token: str, kind: str) -> PlayPurchase | None: ...
    async def acknowledge(self, purchase: PlayPurchase, token: str) -> None: ...


def _ids(value: str) -> set[str]:
    return {x.strip() for x in value.split(",") if x.strip()}


def product_kind(product_id: str) -> str | None:
    s = get_settings()
    if product_id in _ids(s.play_subscription_ids):
        return "subscription"
    if product_id in _ids(s.play_lifetime_ids):
        return "lifetime"
    return None


def _dev_mode() -> bool:
    """No Play credentials and no product ids configured, outside prod: accept any product id (dev tokens only)."""
    s = get_settings()
    return s.env != "prod" and not (s.play_service_account_file and s.play_package_name) and not (
        s.play_subscription_ids or s.play_lifetime_ids
    )


def _parse_time(v: str) -> datetime:
    v = re.sub(r"(\.\d{6})\d+", r"\1", v.replace("Z", "+00:00"))  # Google may send nanoseconds
    return datetime.fromisoformat(v)


class GooglePlayVerifier:
    def __init__(self, package: str, service_account_file: str) -> None:
        from google.oauth2 import service_account

        self.package = package
        self.creds = service_account.Credentials.from_service_account_file(service_account_file, scopes=[SCOPE])

    async def _headers(self) -> dict[str, str]:
        if not self.creds.valid:
            from google.auth.transport.requests import Request

            await asyncio.to_thread(self.creds.refresh, Request())
        return {"Authorization": f"Bearer {self.creds.token}"}

    async def _request(self, method: str, url: str, **kw) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                return await c.request(method, url, headers=await self._headers(), **kw)
        except Exception as e:  # noqa: BLE001
            raise PlayError(str(e)) from e

    async def verify(self, product_id: str, token: str, kind: str) -> PlayPurchase | None:
        if kind == "subscription":
            r = await self._request("GET", f"{API}/{self.package}/purchases/subscriptionsv2/tokens/{token}")
        else:
            r = await self._request("GET", f"{API}/{self.package}/purchases/products/{product_id}/tokens/{token}")
        if r.status_code in (400, 404, 410):
            return None  # unknown / invalid / long-expired token
        if r.status_code != 200:
            raise PlayError(f"Google Play API {r.status_code}: {r.text[:200]}")
        return parse_subscription(r.json(), product_id) if kind == "subscription" else parse_product(r.json(), product_id)

    async def acknowledge(self, purchase: PlayPurchase, token: str) -> None:
        """Best effort. (The app should also call BillingClient.acknowledgePurchase; unacknowledged purchases are
        refunded by Google after 3 days.)"""
        if purchase.kind == "subscription":
            url = f"{API}/{self.package}/purchases/subscriptions/{purchase.product_id}/tokens/{token}:acknowledge"
        else:
            url = f"{API}/{self.package}/purchases/products/{purchase.product_id}/tokens/{token}:acknowledge"
        r = await self._request("POST", url, json={})
        if r.status_code not in (200, 204):
            log.warning("acknowledge failed %s: %s", r.status_code, r.text[:200])


def parse_subscription(data: dict, product_id: str) -> PlayPurchase:
    state = data.get("subscriptionState", "")
    items = data.get("lineItems") or []
    item = next((i for i in items if i.get("productId") == product_id), items[0] if items else {})
    expiry = _parse_time(item["expiryTime"]) if item.get("expiryTime") else None
    now = utcnow()
    if state in SUB_ACTIVE:
        active, until = bool(expiry and expiry > now), expiry  # docs: use expiry time to decide access
    elif state == SUB_GRACE:
        active, until = True, now + timedelta(days=get_settings().play_grace_access_days)
    else:
        active, until = False, expiry
    return PlayPurchase(
        product_id=product_id, kind="subscription", state=state, active=active, access_until=until,
        auto_renewing=bool(item.get("autoRenewingPlan", {}).get("autoRenewEnabled")),
        order_id=data.get("latestOrderId"), test="testPurchase" in data,
        needs_ack=data.get("acknowledgementState") == "ACKNOWLEDGEMENT_STATE_PENDING",
    )


def parse_product(data: dict, product_id: str) -> PlayPurchase:
    ps = int(data.get("purchaseState", 1))  # 0 purchased, 1 canceled, 2 pending
    return PlayPurchase(
        product_id=product_id, kind="lifetime", state=f"PURCHASE_STATE_{ps}", active=ps == 0, access_until=None,
        order_id=data.get("orderId"), test=data.get("purchaseType") == 0,
        needs_ack=int(data.get("acknowledgementState", 1)) == 0 and ps == 0,
    )


class DevVerifier:
    """Local testing without Google: tokens 'dev-sub-*' (30 days), 'dev-lifetime-*', 'dev-expired-*'. Never used in prod."""

    async def verify(self, product_id: str, token: str, kind: str) -> PlayPurchase | None:
        now = utcnow()
        if token.startswith("dev-sub-"):
            return PlayPurchase(product_id, "subscription", "SUBSCRIPTION_STATE_ACTIVE", True, now + timedelta(days=30), True, f"dev-{token}", True)
        if token.startswith("dev-lifetime-"):
            return PlayPurchase(product_id, "lifetime", "PURCHASE_STATE_0", True, None, False, f"dev-{token}", True)
        if token.startswith("dev-expired-"):
            return PlayPurchase(product_id, "subscription", "SUBSCRIPTION_STATE_EXPIRED", False, now - timedelta(days=1), False, f"dev-{token}", True)
        return None

    async def acknowledge(self, purchase: PlayPurchase, token: str) -> None:
        return None


_verifier: PlayVerifier | None = None


def set_verifier(v: PlayVerifier | None) -> None:
    global _verifier
    _verifier = v


def get_verifier() -> PlayVerifier:
    global _verifier
    if _verifier is None:
        s = get_settings()
        if s.play_service_account_file and s.play_package_name:
            _verifier = GooglePlayVerifier(s.play_package_name, s.play_service_account_file)
        elif s.env != "prod":
            _verifier = DevVerifier()
        else:
            raise PlayError("Google Play billing is not configured (PLAY_PACKAGE_NAME / PLAY_SERVICE_ACCOUNT_FILE)")
    return _verifier


async def is_premium(session: AsyncSession, device: Device) -> bool:
    now = utcnow()
    q = select(Entitlement.id).where(
        Entitlement.device_id == device.id, Entitlement.active.is_(True),
        or_(Entitlement.access_until.is_(None), Entitlement.access_until > now),
    ).limit(1)
    return (await session.execute(q)).first() is not None


def _apply(ent: Entitlement, p: PlayPurchase) -> None:
    ent.state, ent.active, ent.access_until = p.state, p.active, p.access_until
    ent.auto_renewing, ent.order_id, ent.test_purchase = p.auto_renewing, p.order_id, p.test
    ent.last_verified_at = utcnow()


async def verify_and_grant(session: AsyncSession, device: Device, product_id: str, token: str) -> Entitlement:
    """Verify a purchase token with Google and attach it to this device (restore = same call with the old token)."""
    kind = product_kind(product_id)
    if kind is None and _dev_mode():
        kind = "lifetime" if token.startswith("dev-lifetime-") else "subscription"
    if kind is None:
        raise UnknownProduct(product_id)
    verifier = get_verifier()
    purchase = await verifier.verify(product_id, token, kind)
    if purchase is None:
        raise InvalidPurchase()

    ent = (await session.execute(select(Entitlement).where(Entitlement.purchase_token == token))).scalar_one_or_none()
    if ent is None:
        ent = Entitlement(device_id=device.id, product_id=product_id, kind=kind, purchase_token=token)
        session.add(ent)
    else:
        ent.device_id = device.id  # reinstall / new phone: the token moves to the device that presents it
    _apply(ent, purchase)
    await session.flush()
    if purchase.active and purchase.needs_ack:
        try:
            await verifier.acknowledge(purchase, token)
        except Exception:  # noqa: BLE001
            log.exception("acknowledge failed (app should acknowledge too)")
    await session.commit()
    return ent


async def refresh_due(session: AsyncSession, limit: int = 500) -> dict:
    """Daily job: re-check subscriptions that are about to expire, are in grace/hold, or were never verified twice."""
    now = utcnow()
    horizon = now + timedelta(days=1, hours=12)
    rows = list(
        (await session.execute(
            select(Entitlement).where(
                Entitlement.kind == "subscription",
                or_(
                    (Entitlement.active.is_(True)) & (Entitlement.access_until < horizon),
                    (Entitlement.active.is_(False)) & Entitlement.state.in_(SUB_RECOVERABLE),
                ),
            ).limit(limit)
        )).scalars()
    )
    checked = changed = errors = 0
    verifier = get_verifier()
    for ent in rows:
        try:
            p = await verifier.verify(ent.product_id, ent.purchase_token, "subscription")
        except PlayError:
            errors += 1
            continue
        checked += 1
        if p is None:  # token no longer known to Google
            if ent.active:
                changed += 1
            ent.active, ent.state = False, "TOKEN_INVALID"
            continue
        if (p.active, p.access_until) != (ent.active, ent.access_until):
            changed += 1
        _apply(ent, p)
    await session.commit()
    return {"checked": checked, "changed": changed, "errors": errors}
