import base64

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import AdReward, Device
from app.services import ads
from tests.conftest import register

ADM = {"X-Admin-Key": "adm"}
KEY_ID = 3335741209
PRIV = ec.generate_private_key(ec.SECP256R1())


class FakeKeys:
    def __init__(self, keys):
        self.keys = keys

    async def get(self, key_id):
        return self.keys.get(key_id)


@pytest.fixture(autouse=True)
def fake_google_keys(monkeypatch):
    monkeypatch.setattr(ads, "_keys", FakeKeys({KEY_ID: PRIV.public_key()}))


def signed_query(nonce, user_id, txn="a1b2c3d4e5f6", ad_unit="1234567890", key_id=KEY_ID, priv=PRIV, **extra):
    """Build a callback query string exactly like AdMob: alphabetical params, signature + key_id last."""
    params = {
        "ad_network": "5450213213286189855", "ad_unit": ad_unit, "custom_data": nonce,
        "reward_amount": "1", "reward_item": "bonus%20credit", "timestamp": "1700000000000",
        "transaction_id": txn, "user_id": user_id, **extra,
    }
    params = {k: v for k, v in params.items() if v is not None}
    content = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    sig = priv.sign(content.encode(), ec.ECDSA(hashes.SHA256()))
    return f"{content}&signature={base64.urlsafe_b64encode(sig).decode().rstrip('=')}&key_id={key_id}"


async def start(client, h):
    r = await client.post("/v1/ads/rewarded/start", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def bonus(device_id):
    async with db.get_sessionmaker()() as s:
        return (await s.execute(select(Device.bonus_credits).where(Device.device_id == device_id))).scalar_one()


async def test_valid_callback_credits_once(client):
    h = await register(client, "device-ads-000001")
    st = await start(client, h)
    assert st["rewards_left_today"] == get_settings().max_rewarded_per_day - 1
    assert (await client.get(f"/v1/ads/rewarded/{st['nonce']}", headers=h)).json()["status"] == "pending"

    q = signed_query(st["nonce"], st["user_id"])
    r = await client.get("/v1/ads/admob/ssv?" + q)
    assert r.status_code == 200 and r.json()["result"] == "credited"
    assert await bonus("device-ads-000001") == 1
    # Google retries / replays: must not double-credit
    r = await client.get("/v1/ads/admob/ssv?" + q)
    assert r.status_code == 200 and r.json()["result"] == "duplicate"
    assert await bonus("device-ads-000001") == 1

    s = (await client.get(f"/v1/ads/rewarded/{st['nonce']}", headers=h)).json()
    assert s["status"] == "credited" and s["credits"] == 1 and s["quota"]["bonus_credits"] == 1


async def test_bad_signature_is_rejected(client):
    h = await register(client, "device-ads-000002")
    st = await start(client, h)
    q = signed_query(st["nonce"], st["user_id"])
    # tampered content (signature no longer matches)
    assert (await client.get("/v1/ads/admob/ssv?" + q.replace("reward_amount=1", "reward_amount=9"))).status_code == 403
    # signed by a different key
    other = ec.generate_private_key(ec.SECP256R1())
    assert (await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], st["user_id"], priv=other))).status_code == 403
    # unknown key id, missing signature, garbage signature
    assert (await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], st["user_id"], key_id=111))).status_code == 403
    assert (await client.get("/v1/ads/admob/ssv?custom_data=x&transaction_id=y")).status_code == 403
    assert (await client.get("/v1/ads/admob/ssv?a=1&signature=!!!&key_id=" + str(KEY_ID))).status_code == 403
    assert await bonus("device-ads-000002") == 0


def test_signature_base64_variants_decode_equally():
    raw = bytes(range(250, 256)) * 12 + b"\xfb\xff"  # bytes that produce '+', '/' in standard base64
    std = base64.b64encode(raw).decode()
    url = base64.urlsafe_b64encode(raw).decode()
    assert "+" in std or "/" in std
    assert ads._b64_any(std) == ads._b64_any(url) == ads._b64_any(url.rstrip("=")) == raw


async def test_percent_encoded_params_are_verified_raw(client):
    """The signature covers the raw query text, so escapes like %20 / %2F must not be re-encoded."""
    h = await register(client, "device-ads-000003")
    st = await start(client, h)
    q = signed_query(st["nonce"], st["user_id"], ad_unit="ca-app-pub-1%2F2", reward_item="bonus%20credit%21")
    assert "%2F" in q and "%20" in q
    r = await client.get("/v1/ads/admob/ssv?" + q)
    assert r.status_code == 200 and r.json()["result"] == "credited"


async def test_unknown_missing_wrong_user_and_ad_unit(client, monkeypatch):
    h = await register(client, "device-ads-000004")
    st = await start(client, h)
    # unknown nonce -> signed OK, nothing credited
    r = await client.get("/v1/ads/admob/ssv?" + signed_query("nope-nonce", st["user_id"], txn="t1"))
    assert r.status_code == 200 and r.json()["result"] == "unknown"
    # no custom_data -> ignored
    r = await client.get("/v1/ads/admob/ssv?" + signed_query(None, st["user_id"], txn="t2"))
    assert r.status_code == 200 and r.json()["result"] == "ignored"
    # user_id of another device
    r = await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], "00000000-0000-0000-0000-000000000000", txn="t3"))
    assert r.json()["result"] == "mismatch"
    # ad unit not in the allow-list
    monkeypatch.setattr(get_settings(), "admob_ad_unit_ids", "999")
    r = await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], st["user_id"], txn="t4"))
    assert r.json()["result"] == "rejected"
    assert await bonus("device-ads-000004") == 0
    monkeypatch.setattr(get_settings(), "admob_ad_unit_ids", "1234567890")
    r = await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], st["user_id"], txn="t5"))
    assert r.json()["result"] == "credited" and await bonus("device-ads-000004") == 1


async def test_nonce_cannot_be_used_by_other_device(client):
    a, b = await register(client, "device-ads-00000A"), await register(client, "device-ads-00000B")
    st = await start(client, a)
    assert (await client.get(f"/v1/ads/rewarded/{st['nonce']}", headers=b)).status_code == 404
    assert (await client.get("/v1/ads/rewarded/x")).status_code == 401


async def test_expired_nonce_and_daily_cap(client, monkeypatch):
    h = await register(client, "device-ads-000005")
    st = await start(client, h)
    monkeypatch.setattr(get_settings(), "rewarded_nonce_ttl_minutes", 0)
    r = await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], st["user_id"], txn="e1"))
    assert r.json()["result"] == "expired" and await bonus("device-ads-000005") == 0
    monkeypatch.setattr(get_settings(), "rewarded_nonce_ttl_minutes", 60)
    monkeypatch.setattr(get_settings(), "max_rewarded_per_day", 2)
    assert (await client.post("/v1/ads/rewarded/start", headers=h)).status_code == 200  # 2nd open attempt
    r = await client.post("/v1/ads/rewarded/start", headers=h)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "reward_limit"


async def test_reward_unlocks_generation_end_to_end(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "free_stories_per_day", 1)
    h = await register(client, "device-ads-000006")
    assert (await client.post("/v1/generate/story", headers=h, json={"idea": "पहली कहानी चाहिए"})).status_code == 200
    assert (await client.post("/v1/generate/story", headers=h, json={"idea": "दूसरी कहानी चाहिए"})).status_code == 429
    st = await start(client, h)
    assert (await client.get("/v1/ads/admob/ssv?" + signed_query(st["nonce"], st["user_id"], txn="z1"))).json()["result"] == "credited"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["can_generate_story"] is True
    assert (await client.post("/v1/generate/story", headers=h, json={"idea": "दूसरी कहानी चाहिए"})).status_code == 200
    q = (await client.get("/v1/generate/quota", headers=h)).json()
    assert q["bonus_credits"] == 0 and q["can_generate_story"] is False


async def test_admin_simulate_reward(client, monkeypatch):
    h = await register(client, "device-ads-000007")
    st = await start(client, h)
    assert (await client.post("/v1/admin/ads/simulate-reward", params={"nonce": st["nonce"]})).status_code == 403
    r = await client.post("/v1/admin/ads/simulate-reward", headers=ADM, params={"nonce": st["nonce"]})
    assert r.json()["result"] == "credited" and await bonus("device-ads-000007") == 1
    monkeypatch.setattr(get_settings(), "env", "prod")
    assert (await client.post("/v1/admin/ads/simulate-reward", headers=ADM, params={"nonce": "x"})).status_code == 404


async def test_key_store_fetch_and_rotation(monkeypatch):
    """VerifierKeys parses Google's JSON and refetches on unknown key id."""
    from cryptography.hazmat.primitives import serialization

    pem = PRIV.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    calls = {"n": 0}

    class R:
        def raise_for_status(self): ...
        def json(self): return {"keys": [{"keyId": KEY_ID, "pem": pem, "base64": "x"}]}

    class C:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): ...
        async def get(self, url):
            calls["n"] += 1
            return R()

    monkeypatch.setattr(ads.httpx, "AsyncClient", C)
    ks = ads.VerifierKeys()
    assert await ks.get(KEY_ID) is not None and calls["n"] == 1
    assert await ks.get(KEY_ID) is not None and calls["n"] == 1  # cached
    assert await ks.get(42) is None and calls["n"] == 1  # unknown id, but fetched <60s ago: no hammering
