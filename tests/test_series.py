from datetime import date, timedelta

from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import Content, Device, Series
from app.services import llm as llm_mod
from app.services import series as series_svc
from app.services.llm import Episode, FakeLLM
from app.workers import worker
from tests.conftest import register

ADM = {"X-Admin-Key": "adm"}
TODAY = lambda: date.today()  # noqa: E731  (tests run in UTC; IST can be +1 day, so keep margins)


async def make_series(client, mood="romantic", total=3, release=None):
    body = {"mood": mood, "total_episodes": total}
    if release:
        body["release_date"] = release.isoformat()
    r = await client.post("/v1/admin/series", headers=ADM, json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def test_series_listing_follow_and_progress(client):
    h = await register(client)
    # release in the past so it is visible regardless of timezone
    info = await make_series(client, total=3, release=TODAY() - timedelta(days=3))
    sid = info["series_id"]

    lst = (await client.get("/v1/series", headers=h)).json()
    assert len(lst) == 1 and lst[0]["released"] == 1 and lst[0]["total_episodes"] == 3 and not lst[0]["is_complete"]

    detail = (await client.get(f"/v1/series/{sid}", headers=h)).json()
    assert detail["characters"] and detail["following"] is False

    eps = (await client.get(f"/v1/series/{sid}/episodes", headers=h)).json()
    assert [e["episode_no"] for e in eps] == [1] and eps[0]["summary"]

    full = (await client.get(f"/v1/content/{eps[0]['id']}", headers=h)).json()
    assert full["type"] == "kahani" and full["episode_no"] == 1 and len(full["body"]) > 200

    assert (await client.put(f"/v1/series/{sid}/follow", headers=h)).status_code == 204
    assert (await client.put(f"/v1/series/{sid}/follow", headers=h)).status_code == 204  # idempotent
    assert (await client.get(f"/v1/series/{sid}", headers=h)).json()["followers"] == 1
    assert (await client.post(f"/v1/series/{sid}/progress", headers=h, json={"episode_no": 1})).status_code == 204
    assert (await client.post(f"/v1/series/{sid}/progress", headers=h, json={"episode_no": 2})).status_code == 422
    eps = (await client.get(f"/v1/series/{sid}/episodes", headers=h)).json()
    assert eps[0]["read"] is True
    mine = (await client.get("/v1/series", headers=h, params={"following": "true"})).json()
    assert len(mine) == 1 and mine[0]["last_read_episode"] == 1
    await client.delete(f"/v1/series/{sid}/follow", headers=h)
    assert (await client.get(f"/v1/series/{sid}", headers=h)).json()["followers"] == 0


async def test_future_episode_hidden_and_not_in_feed(client):
    h = await register(client)
    info = await make_series(client, total=3, release=TODAY() + timedelta(days=3))
    assert (await client.get("/v1/series", headers=h)).json() == []
    assert (await client.get(f"/v1/series/{info['series_id']}", headers=h)).status_code == 404
    assert (await client.get(f"/v1/content/{info['episode1_id']}", headers=h)).status_code == 404
    # episodes never appear in the shayari feed/daily
    past = await make_series(client, release=TODAY() - timedelta(days=2))
    assert (await client.get("/v1/feed", headers=h)).json()["items"] == []
    assert (await client.get("/v1/daily", headers=h)).json()["items"] == []
    assert past["episode1_id"]


async def test_episodes_use_previous_summaries_and_series_completes(client):
    seen = []

    class Spy(FakeLLM):
        async def episode(self, ctx):
            seen.append((ctx.number, list(ctx.previous_summaries), ctx.last_ending))
            return await super().episode(ctx)

    llm_mod.set_llm(Spy())
    async with db.get_sessionmaker()() as s:
        d0 = TODAY() - timedelta(days=10)
        series = await series_svc.create_series(s, llm_mod.get_llm(), "love", total=3, first_date=d0)
        for i in range(3):
            assert await series_svc.generate_next_episode(s, llm_mod.get_llm(), series, d0 + timedelta(days=i))
        assert await series_svc.generate_next_episode(s, llm_mod.get_llm(), series, d0 + timedelta(days=5)) is None
        await s.commit()
        assert series.status == "completed" and series.generated_count == 3
    assert [n for n, _, _ in seen] == [1, 2, 3]
    assert seen[0][1] == [] and seen[0][2] is None
    assert len(seen[2][1]) == 2 and all(seen[2][1]) and seen[2][2]  # summaries + last ending passed along


async def test_release_due_and_nightly_job(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "active_series_target", 3)
    async with db.get_sessionmaker()() as s:
        res = await series_svc.nightly(s, llm_mod.get_llm(), TODAY() + timedelta(days=1))
        assert res["series_created"] == 3 and res["released"] == 3
        moods = {m for (m,) in (await s.execute(select(Series.mood))).all()}
        assert len(moods) == 3  # spread across moods
        # same day again: nothing is due (cadence pushes next_episode_date forward)
        res2 = await series_svc.nightly(s, llm_mod.get_llm(), TODAY() + timedelta(days=1))
        assert res2["series_created"] == 0 and res2["released"] == 0
        res3 = await series_svc.nightly(s, llm_mod.get_llm(), TODAY() + timedelta(days=2))
        assert res3["released"] == 3
    out = await worker.job_generate_daily({})
    assert out["created"] == 12 and "released" in out["series"]


async def test_bad_episode_is_rejected_and_retried(client):
    calls = {"n": 0}

    class Flaky(FakeLLM):
        async def episode(self, ctx):
            calls["n"] += 1
            if calls["n"] == 1:
                return Episode("x", "तू हरामी है " * 30, "सार", "bad")  # moderation must catch
            if calls["n"] == 2:
                return Episode("x", "छोटा", "सार", "bad")  # too short
            return await super().episode(ctx)

    llm_mod.set_llm(Flaky())
    async with db.get_sessionmaker()() as s:
        series = await series_svc.create_series(s, llm_mod.get_llm(), "sad", total=2, first_date=TODAY())
        c = await series_svc.generate_next_episode(s, llm_mod.get_llm(), series, TODAY())
        assert c is not None and calls["n"] == 3 and c.episode_no == 1


async def test_story_generator_quota_privacy_and_safety(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "free_stories_per_day", 1)
    a, b = await register(client, "device-A-0000002"), await register(client, "device-B-0000002")
    r = await client.post("/v1/generate/story", headers=a, json={"idea": "दादी और पुराना संदूक", "mood": "love"})
    assert r.status_code == 200 and r.json()["status"] == "ok"
    story = r.json()["content"]
    assert story["type"] == "kahani" and len(story["body"]) > 200
    assert r.json()["quota"]["story_free_left"] == 0 and r.json()["quota"]["free_left"] == 3  # separate pools
    assert (await client.get(f"/v1/content/{story['id']}", headers=a)).status_code == 200
    assert (await client.get(f"/v1/content/{story['id']}", headers=b)).status_code == 404  # private
    r2 = await client.post("/v1/generate/story", headers=a, json={"idea": "एक और कहानी चाहिए"})
    assert r2.status_code == 429 and r2.json()["detail"]["code"] == "quota_exceeded"
    # self-harm idea -> support message, no story, no quota used
    r3 = await client.post("/v1/generate/story", headers=b, json={"idea": "मैं मरना चाहता हूँ इस पर कहानी", "mood": "sad"})
    assert r3.json()["status"] == "support" and "14416" in r3.json()["message"] and r3.json()["content"] is None
    assert (await client.get("/v1/generate/quota", headers=b)).json()["story_free_left"] == 1
    # bonus credit lets A generate another
    async with db.get_sessionmaker()() as s:
        d = (await s.execute(select(Device).where(Device.device_id == "device-A-0000002"))).scalar_one()
        d.bonus_credits = 1
        await s.commit()
    assert (await client.post("/v1/generate/story", headers=a, json={"idea": "एक और कहानी चाहिए"})).status_code == 200
    assert (await client.get("/v1/generate/quota", headers=a)).json()["bonus_credits"] == 0


async def test_admin_series_endpoints(client):
    assert (await client.get("/v1/admin/series")).status_code == 403
    info = await make_series(client, total=2, release=TODAY() - timedelta(days=1))
    sid = info["series_id"]
    r = await client.post(f"/v1/admin/series/{sid}/next-episode", headers=ADM, params={"release_date": TODAY().isoformat()})
    assert r.status_code == 200 and r.json()["episode_no"] == 2 and r.json()["series_status"] == "completed"
    assert (await client.post(f"/v1/admin/series/{sid}/next-episode", headers=ADM)).status_code == 409
    assert (await client.get("/v1/admin/series", headers=ADM)).json()[0]["generated"] == 2
