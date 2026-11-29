from datetime import date, timedelta

from sqlalchemy import select

from app.core import db
from app.models import Device
from app.services import moderation, streak
from app.services.llm import Generated
from app.services import llm as llm_mod
from tests.conftest import register

ADM = {"X-Admin-Key": "adm"}


async def seed_daily(client, per_mood=3):
    r = await client.post("/v1/admin/daily/generate", headers=ADM, params={"per_mood": per_mood})
    assert r.status_code == 200, r.text
    return r.json()


async def test_register_idempotent_and_auth(client):
    h = await register(client)
    assert (await client.get("/v1/devices/me")).status_code == 401
    me = await client.get("/v1/devices/me", headers=h)
    assert me.status_code == 200
    r2 = await client.post("/v1/devices/register", json={"device_id": "device-0001-abcdef"})
    assert r2.status_code == 200
    async with db.get_sessionmaker()() as s:
        assert len((await s.execute(select(Device))).scalars().all()) == 1


async def test_daily_and_feed(client):
    h = await register(client)
    res = await seed_daily(client)
    assert res["created"] == 12  # 4 moods x 3
    daily = (await client.get("/v1/daily", headers=h)).json()
    assert len(daily["items"]) == 12
    feed = (await client.get("/v1/feed", headers=h, params={"limit": 5})).json()
    assert len(feed["items"]) == 5 and feed["next_cursor"] == "5"
    page2 = (await client.get("/v1/feed", headers=h, params={"limit": 5, "cursor": "5"})).json()
    ids1 = {i["id"] for i in feed["items"]}
    assert not ids1 & {i["id"] for i in page2["items"]}
    sad = (await client.get("/v1/feed", headers=h, params={"mood": "sad"})).json()
    assert len(sad["items"]) == 3 and all(i["mood"] == "sad" for i in sad["items"])
    assert (await client.get("/v1/feed", headers=h, params={"mood": "bad"})).status_code == 422


async def test_future_content_hidden(client):
    h = await register(client)
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    await client.post("/v1/admin/daily/generate", headers=ADM, params={"per_mood": 1, "for_date": tomorrow})
    assert (await client.get("/v1/feed", headers=h)).json()["items"] == []
    assert (await client.get("/v1/daily", headers=h)).json()["items"] == []


async def test_events_like_idempotent_and_ranking(client):
    h = await register(client)
    await seed_daily(client)
    items = (await client.get("/v1/feed", headers=h, params={"mood": "love"})).json()["items"]
    target = items[-1]["id"]
    evs = [{"content_id": target, "type": "view"}, {"content_id": target, "type": "like"},
           {"content_id": target, "type": "like"}, {"content_id": target, "type": "share"},
           {"content_id": target, "type": "read", "value": 9000}]
    assert (await client.post("/v1/events", headers=h, json={"events": evs})).json()["accepted"] == 5
    after = (await client.get("/v1/feed", headers=h, params={"mood": "love"})).json()["items"]
    top = after[0]
    assert top["id"] == target and top["likes"] == 1 and top["shares"] == 1 and top["liked"] is True
    await client.post("/v1/events", headers=h, json={"events": [{"content_id": target, "type": "unlike"}]})
    again = (await client.get("/v1/feed", headers=h, params={"mood": "love"})).json()["items"]
    assert next(i for i in again if i["id"] == target)["likes"] == 0


async def test_favourites(client):
    h = await register(client)
    await seed_daily(client, 1)
    cid = (await client.get("/v1/feed", headers=h)).json()["items"][0]["id"]
    assert (await client.put(f"/v1/favourites/{cid}", headers=h)).status_code == 204
    assert (await client.put(f"/v1/favourites/{cid}", headers=h)).status_code == 204  # idempotent
    favs = (await client.get("/v1/favourites", headers=h)).json()["items"]
    assert len(favs) == 1 and favs[0]["saved"] is True
    await client.delete(f"/v1/favourites/{cid}", headers=h)
    assert (await client.get("/v1/favourites", headers=h)).json()["items"] == []


async def test_name_shayari_quota_and_privacy(client, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "free_generations_per_day", 2)
    a, b = await register(client, "device-A-0000001"), await register(client, "device-B-0000001")
    r = await client.post("/v1/generate/name-shayari", headers=a, json={"name": "आरती", "mood": "romantic"})
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert "आरती" in r.json()["content"]["body"]
    assert r.json()["quota"]["free_left"] == 1
    private_id = r.json()["content"]["id"]
    # other device cannot see / interact with it, and it never shows in public feed
    assert (await client.put(f"/v1/favourites/{private_id}", headers=b)).status_code == 404
    feed = (await client.get("/v1/feed", headers=a)).json()["items"]
    assert private_id not in {i["id"] for i in feed}
    assert (await client.post("/v1/generate/my-words", headers=a, json={"text": "तुम्हारी याद आती है", "mood": "love"})).status_code == 200
    r3 = await client.post("/v1/generate/name-shayari", headers=a, json={"name": "Ravi"})
    assert r3.status_code == 429 and r3.json()["detail"]["code"] == "quota_exceeded"
    # bonus credit (later: rewarded ad) unlocks one more
    async with db.get_sessionmaker()() as s:
        d = (await s.execute(select(Device).where(Device.device_id == "device-A-0000001"))).scalar_one()
        d.bonus_credits = 1
        await s.commit()
    assert (await client.post("/v1/generate/name-shayari", headers=a, json={"name": "Ravi"})).status_code == 200
    assert (await client.get("/v1/generate/quota", headers=a)).json()["bonus_credits"] == 0


async def test_input_validation_and_moderation(client):
    h = await register(client)
    assert (await client.post("/v1/generate/name-shayari", headers=h, json={"name": "<script>"})).status_code == 422
    r = await client.post("/v1/generate/my-words", headers=h, json={"text": "मैं मरना चाहता हूँ अब", "mood": "sad"})
    assert r.json()["status"] == "support" and "14416" in r.json()["message"]
    for t in ("मरने का मन है", "jeene ka mann nahi hai", "मुझे सुसाइड के ख़याल आते हैं"):
        r = await client.post("/v1/generate/my-words", headers=h, json={"text": t, "mood": "sad"})
        assert r.json()["status"] == "support", t
    r = await client.post("/v1/generate/my-words", headers=h, json={"text": "I want to die tonight", "mood": "sad"})
    assert r.json()["status"] == "support" and "14416" in r.json()["message"] and r.json()["content"] is None
    r = await client.post("/v1/generate/my-words", headers=h, json={"text": "tu chutiya hai bhai", "mood": "love"})
    assert r.json()["status"] == "blocked"
    # blocked / support attempts must not use quota
    assert (await client.get("/v1/generate/quota", headers=h)).json()["free_left"] == 3


async def test_output_moderation_blocks_bad_llm(client):
    h = await register(client)

    class Bad:
        async def shayari(self, *a, **k):
            return Generated("x", "जीना नहीं चाहता मैं अब\nबस खत्म सब", "bad")
        async def quote(self, *a, **k):
            return Generated(None, "x", "bad")

    llm_mod.set_llm(Bad())
    r = await client.post("/v1/generate/my-words", headers=h, json={"text": "कोई उदास बात है", "mood": "sad"})
    assert r.status_code == 503
    assert (await client.get("/v1/generate/quota", headers=h)).json()["free_left"] == 3


async def test_streak(client):
    h = await register(client)
    r = (await client.post("/v1/devices/checkin", headers=h)).json()
    assert r["streak_count"] == 1 and r["first_today"] is True
    r = (await client.post("/v1/devices/checkin", headers=h)).json()
    assert r["streak_count"] == 1 and r["first_today"] is False


def test_streak_logic():
    d = Device(device_id="x", timezone="Asia/Kolkata", streak_count=0, longest_streak=0)
    t = date(2026, 1, 1)
    streak.checkin(d, t); streak.checkin(d, t + timedelta(days=1)); streak.checkin(d, t + timedelta(days=2))
    assert d.streak_count == 3
    streak.checkin(d, t + timedelta(days=5))
    assert d.streak_count == 1 and d.longest_streak == 3


def test_moderation_unit():
    assert moderation.check_input("दिल टूट गया, तुम याद आते हो").allowed  # sad but fine
    assert moderation.check_input("आत्महत्या").category == "self_harm"
    assert moderation.check_input("abc").allowed  # 'bc' inside a word is fine
    assert not moderation.check_output("तू हरामी है").allowed


async def test_admin_requires_key(client):
    assert (await client.get("/v1/admin/contents")).status_code == 403
    assert (await client.get("/v1/admin/contents", headers=ADM, params={"status": "published"})).status_code == 200
