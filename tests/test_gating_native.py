from datetime import date, timedelta

import pytest

from app.core.config import get_settings
from app.services import premium as P
from tests.conftest import register
from tests.test_ads import KEY_ID, PRIV, FakeKeys, signed_query  # noqa: F401  (signing helpers for AdMob callbacks)
from tests.test_premium import FakeVerifier, sub

ADM = {"X-Admin-Key": "adm"}


@pytest.fixture(autouse=True)
def google_keys(monkeypatch):
    from app.services import ads

    monkeypatch.setattr(ads, "_keys", FakeKeys({KEY_ID: PRIV.public_key()}))
    monkeypatch.setattr(get_settings(), "play_subscription_ids", "adfree_monthly")


async def series_with_episodes(client, n=4):
    d0 = date.today() - timedelta(days=10)
    r = await client.post("/v1/admin/series", headers=ADM, json={"mood": "love", "total_episodes": n, "release_date": d0.isoformat()})
    sid = r.json()["series_id"]
    for i in range(1, n):
        assert (await client.post(f"/v1/admin/series/{sid}/next-episode", headers=ADM, params={"release_date": (d0 + timedelta(days=i)).isoformat()})).status_code == 200
    return sid


async def episodes(client, h, sid):
    return (await client.get(f"/v1/series/{sid}/episodes", headers=h)).json()


async def watch_ad_for(client, h, nonce_resp, txn):
    q = signed_query(nonce_resp["nonce"], nonce_resp["user_id"], txn=txn)
    r = await client.get("/v1/ads/admob/ssv?" + q)
    assert r.status_code == 200 and r.json()["result"] == "credited", r.text


# ---------------- episode gating ----------------

async def test_first_episodes_free_rest_locked_and_unlock_by_ad(client):
    h = await register(client, "device-gate-000001")
    sid = await series_with_episodes(client, 4)
    eps = await episodes(client, h, sid)
    assert [e["locked"] for e in eps] == [False, False, True, True]  # free_episodes_per_series = 2

    ep3 = eps[2]["id"]
    c = (await client.get(f"/v1/content/{ep3}", headers=h)).json()
    assert c["locked"] is True and c["body"] == "" and c["episode_no"] == 3  # text withheld, not just flagged
    assert (await client.get(f"/v1/content/{eps[1]['id']}", headers=h)).json()["body"] != ""
    assert (await client.post(f"/v1/series/{sid}/progress", headers=h, json={"episode_no": 3})).status_code == 403
    # favourites must not leak a locked body either
    await client.put(f"/v1/favourites/{ep3}", headers=h)
    fav = (await client.get("/v1/favourites", headers=h)).json()["items"][0]
    assert fav["locked"] is True and fav["body"] == ""

    # unlocking an already-free episode is refused; unknown / non-episode too
    assert (await client.post("/v1/ads/rewarded/start", headers=h, json={"purpose": "unlock", "content_id": eps[0]["id"]})).status_code == 409
    assert (await client.post("/v1/ads/rewarded/start", headers=h, json={"purpose": "unlock", "content_id": "00000000-0000-0000-0000-000000000000"})).status_code == 404

    st = (await client.post("/v1/ads/rewarded/start", headers=h, json={"purpose": "unlock", "content_id": ep3})).json()
    assert (await client.get(f"/v1/ads/rewarded/{st['nonce']}", headers=h)).json()["purpose"] == "unlock"
    await watch_ad_for(client, h, st, "gate-t1")
    done = (await client.get(f"/v1/ads/rewarded/{st['nonce']}", headers=h)).json()
    assert done["status"] == "credited" and done["content_id"] == ep3 and done["quota"]["bonus_credits"] == 0  # no credits given

    c = (await client.get(f"/v1/content/{ep3}", headers=h)).json()
    assert c["locked"] is False and len(c["body"]) > 100
    assert [e["locked"] for e in await episodes(client, h, sid)] == [False, False, False, True]  # only ep3 opened
    assert (await client.post(f"/v1/series/{sid}/progress", headers=h, json={"episode_no": 3})).status_code == 204
    # replay of the same callback must not matter
    q = signed_query(st["nonce"], st["user_id"], txn="gate-t1")
    assert (await client.get("/v1/ads/admob/ssv?" + q)).json()["result"] == "duplicate"


async def test_unlocks_are_per_device_and_premium_opens_everything(client):
    a = await register(client, "device-gate-00000A")
    b = await register(client, "device-gate-00000B")
    c = await register(client, "device-gate-00000C")
    sid = await series_with_episodes(client, 4)
    ep4 = (await episodes(client, a, sid))[3]["id"]
    st = (await client.post("/v1/ads/rewarded/start", headers=a, json={"purpose": "unlock", "content_id": ep4})).json()
    await watch_ad_for(client, a, st, "gate-t2")
    assert (await client.get(f"/v1/content/{ep4}", headers=a)).json()["locked"] is False
    assert (await client.get(f"/v1/content/{ep4}", headers=b)).json()["locked"] is True  # B never watched an ad
    P.set_verifier(FakeVerifier({"tok-gate-prem-01": sub()}))
    await client.post("/v1/premium/verify", headers=c, json={"product_id": "adfree_monthly", "purchase_token": "tok-gate-prem-01"})
    assert [e["locked"] for e in await episodes(client, c, sid)] == [False] * 4
    assert (await client.get(f"/v1/content/{ep4}", headers=c)).json()["body"] != ""


async def test_credit_ads_still_give_bonus_credits(client):
    h = await register(client, "device-gate-000009")
    st = (await client.post("/v1/ads/rewarded/start", headers=h)).json()  # no body = old behaviour
    await watch_ad_for(client, h, st, "gate-t3")
    assert (await client.get("/v1/generate/quota", headers=h)).json()["bonus_credits"] == 1


# ---------------- native ads ----------------

async def seed(client):
    assert (await client.post("/v1/admin/daily/generate", headers=ADM, params={"per_mood": 3})).status_code == 200


async def test_feed_ad_slots_are_consistent_across_pages(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "native_ad_first_after", 3)
    monkeypatch.setattr(get_settings(), "native_ad_every", 6)
    h = await register(client, "device-nat-0000001")
    await seed(client)
    full = (await client.get("/v1/feed", headers=h, params={"limit": 12})).json()
    assert full["ad_slots"] == [3, 9]  # an ad before the 4th item, then every 6
    p1 = (await client.get("/v1/feed", headers=h, params={"limit": 5})).json()
    p2 = (await client.get("/v1/feed", headers=h, params={"limit": 5, "cursor": p1["next_cursor"]})).json()
    assert p1["ad_slots"] == [3] and p2["ad_slots"] == [4]  # abs index 9 -> page 2, position 4
    assert (await client.get("/v1/favourites", headers=h)).json()["ad_slots"] == []


async def test_no_ads_for_premium_or_when_disabled(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "play_subscription_ids", "adfree_monthly")
    h = await register(client, "device-nat-0000002")
    await seed(client)
    assert (await client.get("/v1/feed", headers=h, params={"limit": 12})).json()["ad_slots"] != []
    P.set_verifier(FakeVerifier({"tok-nat-prem-0001": sub()}))
    await client.post("/v1/premium/verify", headers=h, json={"product_id": "adfree_monthly", "purchase_token": "tok-nat-prem-0001"})
    assert (await client.get("/v1/feed", headers=h, params={"limit": 12})).json()["ad_slots"] == []
    h2 = await register(client, "device-nat-0000003")
    monkeypatch.setattr(get_settings(), "ads_enabled", False)
    assert (await client.get("/v1/feed", headers=h2, params={"limit": 12})).json()["ad_slots"] == []
    assert (await client.get("/v1/config", headers=h2)).json()["ads"]["enabled"] is False


async def test_config_payload(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "admob_native_unit_android", "ca-app-pub-1/2")
    monkeypatch.setattr(get_settings(), "play_lifetime_ids", "adfree_lifetime")
    h = await register(client, "device-nat-0000004")
    cfg = (await client.get("/v1/config", headers=h)).json()
    assert cfg["ads"]["native"] == {"enabled": True, "first_after": 3, "every": 6, "unit_android": "ca-app-pub-1/2", "unit_ios": ""}
    assert cfg["gating"]["free_episodes_per_series"] == 2 and cfg["moods"] == ["romantic", "sad", "god", "love"]
    assert cfg["premium_products"] == {"subscriptions": ["adfree_monthly"], "lifetime": ["adfree_lifetime"]}
    assert "video" in cfg and (await client.get("/v1/config")).status_code == 401


async def test_ad_events_and_admin_summary(client):
    h = await register(client, "device-nat-0000005")
    ev = [{"placement": "feed", "action": "impression"}] * 3 + [
        {"placement": "feed", "action": "click"},
        {"placement": "feed", "action": "paid", "value_micros": 1_500_000, "currency": "usd"},
        {"placement": "reader", "format": "native", "action": "failed"},
    ]
    assert (await client.post("/v1/ads/events", headers=h, json={"events": ev})).status_code == 204
    assert (await client.post("/v1/ads/events", headers=h, json={"events": [{"placement": "nope", "action": "click"}]})).status_code == 422
    assert (await client.get("/v1/admin/ads/summary")).status_code == 403
    s = (await client.get("/v1/admin/ads/summary", headers=ADM)).json()
    counts = {(e["placement"], e["action"]): e["count"] for e in s["events"]}
    assert counts[("feed", "impression")] == 3 and counts[("feed", "click")] == 1 and counts[("reader", "failed")] == 1
    assert s["revenue"] == [{"currency": "USD", "amount": 1.5}] and s["premium_active"] == 0
