from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import Entitlement, utcnow
from app.services import premium as P
from tests.conftest import register

ADM = {"X-Admin-Key": "adm"}


class FakeVerifier:
    """token -> PlayPurchase (or None = invalid, or an Exception to raise)."""

    def __init__(self, table):
        self.table, self.acked = table, []

    async def verify(self, product_id, token, kind):
        r = self.table.get(token)
        if isinstance(r, Exception):
            raise r
        return r

    async def acknowledge(self, purchase, token):
        self.acked.append(token)


def sub(active=True, days=30, state="SUBSCRIPTION_STATE_ACTIVE", ack=False):
    return P.PlayPurchase("adfree_monthly", "subscription", state, active, utcnow() + timedelta(days=days), True, "GPA.1", False, ack)


@pytest.fixture(autouse=True)
def configured_products(monkeypatch):
    monkeypatch.setattr(get_settings(), "play_subscription_ids", "adfree_monthly,adfree_yearly")
    monkeypatch.setattr(get_settings(), "play_lifetime_ids", "adfree_lifetime")


async def status(client, h):
    return (await client.get("/v1/premium/status", headers=h)).json()


async def test_subscription_verify_turns_ads_off_and_raises_limits(client):
    h = await register(client, "device-prem-000001")
    P.set_verifier(fv := FakeVerifier({"tok-active-0001": sub(ack=True)}))
    assert (await client.get("/v1/config", headers=h)).json()["ads"]["enabled"] is True
    q0 = (await client.get("/v1/generate/quota", headers=h)).json()
    assert q0["premium"] is False and q0["free_per_day"] == get_settings().free_generations_per_day

    r = await client.post("/v1/premium/verify", headers=h, json={"product_id": "adfree_monthly", "purchase_token": "tok-active-0001"})
    assert r.status_code == 200 and r.json()["premium"] is True and r.json()["kind"] == "subscription" and r.json()["auto_renewing"] is True
    assert fv.acked == ["tok-active-0001"]  # pending acknowledgement was sent

    cfg = (await client.get("/v1/config", headers=h)).json()
    assert cfg["premium"] is True and cfg["ads"]["enabled"] is False and cfg["ads"]["native"]["enabled"] is False
    q = (await client.get("/v1/generate/quota", headers=h)).json()
    assert q["premium"] is True and q["free_per_day"] == get_settings().premium_generations_per_day
    assert q["story_free_per_day"] == get_settings().premium_stories_per_day
    assert (await status(client, h))["premium"] is True


async def test_invalid_unknown_and_billing_errors(client):
    h = await register(client, "device-prem-000002")
    P.set_verifier(FakeVerifier({"tok-bad-0000001": None, "tok-down-000001": P.PlayError("boom")}))
    body = lambda p, t: {"product_id": p, "purchase_token": t}  # noqa: E731
    r = await client.post("/v1/premium/verify", headers=h, json=body("adfree_monthly", "tok-bad-0000001"))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_purchase"
    r = await client.post("/v1/premium/verify", headers=h, json=body("not_a_product", "tok-bad-0000001"))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "unknown_product"
    r = await client.post("/v1/premium/verify", headers=h, json=body("adfree_monthly", "tok-down-000001"))
    assert r.status_code == 503 and r.json()["detail"]["code"] == "billing_unavailable"
    assert (await client.post("/v1/premium/verify", json=body("adfree_monthly", "tok-bad-0000001"))).status_code == 401
    assert (await status(client, h))["premium"] is False


async def test_expired_subscription_gives_no_premium(client):
    h = await register(client, "device-prem-000003")
    P.set_verifier(FakeVerifier({"tok-exp-0000001": sub(False, -2, "SUBSCRIPTION_STATE_EXPIRED")}))
    r = await client.post("/v1/premium/verify", headers=h, json={"product_id": "adfree_monthly", "purchase_token": "tok-exp-0000001"})
    assert r.status_code == 200 and r.json()["premium"] is False and r.json()["state"] == "SUBSCRIPTION_STATE_EXPIRED"
    assert (await client.get("/v1/config", headers=h)).json()["ads"]["enabled"] is True


async def test_lifetime_and_restore_moves_token_to_new_device(client):
    a, b = await register(client, "device-prem-00000A"), await register(client, "device-prem-00000B")
    life = P.PlayPurchase("adfree_lifetime", "lifetime", "PURCHASE_STATE_0", True, None, False, "GPA.2", False, False)
    P.set_verifier(FakeVerifier({"tok-life-0000001": life}))
    r = await client.post("/v1/premium/verify", headers=a, json={"product_id": "adfree_lifetime", "purchase_token": "tok-life-0000001"})
    assert r.json()["premium"] is True and r.json()["kind"] == "lifetime" and r.json()["access_until"] is None
    # reinstall / new phone: same token presented by device B -> B gets it, A loses it (one purchase = one device)
    r = await client.post("/v1/premium/verify", headers=b, json={"product_id": "adfree_lifetime", "purchase_token": "tok-life-0000001"})
    assert r.json()["premium"] is True
    assert (await status(client, b))["premium"] is True and (await status(client, a))["premium"] is False
    async with db.get_sessionmaker()() as s:
        assert len((await s.execute(select(Entitlement))).scalars().all()) == 1


async def test_refresh_job_follows_renewal_and_cancellation(client):
    a, b = await register(client, "device-prem-00000C"), await register(client, "device-prem-00000D")
    soon = sub(days=0)  # expires "now+0d": due for refresh
    soon.access_until = utcnow() + timedelta(hours=3)
    P.set_verifier(fv := FakeVerifier({"tok-renew-000001": soon, "tok-cancel-00001": soon}))
    for h, tok in ((a, "tok-renew-000001"), (b, "tok-cancel-00001")):
        assert (await client.post("/v1/premium/verify", headers=h, json={"product_id": "adfree_monthly", "purchase_token": tok})).json()["premium"]
    fv.table["tok-renew-000001"] = sub(days=30)  # renewed
    fv.table["tok-cancel-00001"] = sub(False, -1, "SUBSCRIPTION_STATE_EXPIRED")  # lapsed
    async with db.get_sessionmaker()() as s:
        res = await P.refresh_due(s)
    assert res == {"checked": 2, "changed": 2, "errors": 0}
    assert (await status(client, a))["premium"] is True and (await status(client, b))["premium"] is False
    ent = (await status(client, a))
    assert ent["access_until"] > (utcnow() + timedelta(days=29)).isoformat()


def test_parse_subscription_states(monkeypatch):
    def raw(state, expiry, auto=True, ack="ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED", test=False):
        d = {"subscriptionState": state, "acknowledgementState": ack, "latestOrderId": "GPA.3",
             "lineItems": [{"productId": "adfree_monthly", "expiryTime": expiry, "autoRenewingPlan": {"autoRenewEnabled": auto}}]}
        if test:
            d["testPurchase"] = {}
        return d

    future = (utcnow() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")  # Google can send nanoseconds
    past = (utcnow() - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    p = P.parse_subscription(raw("SUBSCRIPTION_STATE_ACTIVE", future, ack="ACKNOWLEDGEMENT_STATE_PENDING", test=True), "adfree_monthly")
    assert p.active and p.needs_ack and p.test and p.auto_renewing and p.order_id == "GPA.3"
    assert P.parse_subscription(raw("SUBSCRIPTION_STATE_CANCELED", future, auto=False), "adfree_monthly").active  # until expiry
    assert not P.parse_subscription(raw("SUBSCRIPTION_STATE_CANCELED", past, auto=False), "adfree_monthly").active
    g = P.parse_subscription(raw("SUBSCRIPTION_STATE_IN_GRACE_PERIOD", past), "adfree_monthly")
    assert g.active and g.access_until > utcnow()  # short grace access by our policy
    for st in ("SUBSCRIPTION_STATE_ON_HOLD", "SUBSCRIPTION_STATE_PAUSED", "SUBSCRIPTION_STATE_EXPIRED", "SUBSCRIPTION_STATE_PENDING"):
        assert not P.parse_subscription(raw(st, future), "adfree_monthly").active, st


def test_parse_product():
    assert P.parse_product({"purchaseState": 0, "acknowledgementState": 0, "orderId": "GPA.4"}, "adfree_lifetime").needs_ack
    assert P.parse_product({"purchaseState": 0, "acknowledgementState": 1}, "x").active
    for st in (1, 2):
        assert not P.parse_product({"purchaseState": st}, "x").active


async def test_dev_verifier_when_nothing_configured(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "play_subscription_ids", "")
    monkeypatch.setattr(get_settings(), "play_lifetime_ids", "")
    h = await register(client, "device-prem-000007")
    r = await client.post("/v1/premium/verify", headers=h, json={"product_id": "anything", "purchase_token": "dev-sub-123456789"})
    assert r.status_code == 200 and r.json()["premium"] is True
    assert (await client.post("/v1/premium/verify", headers=h, json={"product_id": "anything", "purchase_token": "real-looking-token"})).status_code == 422
    monkeypatch.setattr(get_settings(), "env", "prod")  # never in production
    P.set_verifier(None)
    r = await client.post("/v1/premium/verify", headers=h, json={"product_id": "anything", "purchase_token": "dev-sub-123456789"})
    assert r.status_code in (422, 503)
