import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import Content, Generation, Video, utcnow
from app.services import premium as P
from app.services import video as V
from tests.conftest import register
from tests.test_premium import FakeVerifier, sub

pytestmark = pytest.mark.skipif(not V.video_ready(), reason="ffmpeg / fonts / raqm not available here")
ADM = {"X-Admin-Key": "adm"}


@pytest.fixture(autouse=True)
def fast_videos(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "video_seconds", 2)
    monkeypatch.setattr(s, "free_videos_per_day", 2)
    monkeypatch.setattr(s, "public_base_url", "http://t")


async def a_shayari(client, h, mood="love"):
    await client.post("/v1/admin/daily/generate", headers=ADM, params={"per_mood": 3})
    items = (await client.get("/v1/feed", headers=h, params={"mood": mood})).json()["items"]
    return next(i for i in items if i["type"] == "shayari")["id"]


async def wait_ready(client, h, vid, timeout=90):
    for _ in range(int(timeout / 0.25)):
        v = (await client.get(f"/v1/video/{vid}", headers=h)).json()
        if v["status"] in ("ready", "failed"):
            return v
        await asyncio.sleep(0.25)
    raise AssertionError("render did not finish")


async def test_render_download_and_dedupe(client):
    h = await register(client, "device-vid-0000001")
    cid = await a_shayari(client, h)
    styles = (await client.get("/v1/video/styles", headers=h)).json()
    assert len(styles) == 8 and {s["mood"] for s in styles} == {"romantic", "sad", "god", "love"}

    r = await client.post("/v1/video/render", headers=h, json={"content_id": cid})
    assert r.status_code == 200 and r.json()["status"] in ("queued", "rendering") and r.json()["url"] is None
    assert r.json()["style"] == "love_sunset"  # default style follows the content's mood
    v = await wait_ready(client, h, r.json()["id"])
    assert v["status"] == "ready" and v["url"].startswith("http://t/media/videos/") and v["url"].endswith(".mp4")
    assert 5_000 < v["size_bytes"] < 5_000_000

    dl = await client.get(v["url"].replace("http://t", ""))
    assert dl.status_code == 200 and dl.headers["content-type"] == "video/mp4" and dl.content[4:8] == b"ftyp"
    assert len(dl.content) == v["size_bytes"]

    # same content + style again: same video, no extra quota
    q_before = (await client.get("/v1/generate/quota", headers=h)).json()["video_free_left"]
    r2 = await client.post("/v1/video/render", headers=h, json={"content_id": cid})
    assert r2.json()["id"] == r.json()["id"] and r2.json()["status"] == "ready"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["video_free_left"] == q_before == 1


async def test_output_is_a_real_vertical_silent_h264(client):
    import json
    import subprocess

    h = await register(client, "device-vid-0000002")
    cid = await a_shayari(client, h, "god")
    vid = (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "style": "god_gold"})).json()["id"]
    v = await wait_ready(client, h, vid)
    path = Path(get_settings().media_dir) / "videos" / f"{vid}.mp4"
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout)
    streams = probe["streams"]
    assert [s["codec_type"] for s in streams] == ["video"]  # no audio track: music-free
    vs = streams[0]
    assert (vs["codec_name"], vs["pix_fmt"], vs["width"], vs["height"]) == ("h264", "yuv420p", 720, 1280)
    assert abs(float(vs["duration"]) - 2.0) < 0.2 and v["duration_s"] == 2


async def test_quota_ads_unlock_more_and_validation(client):
    h = await register(client, "device-vid-0000003")
    cid = await a_shayari(client, h)
    for style in ("love_sunset", "love_blush"):
        r = await client.post("/v1/video/render", headers=h, json={"content_id": cid, "style": style})
        assert r.status_code == 200
    r = await client.post("/v1/video/render", headers=h, json={"content_id": cid, "style": "sad_rain"})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "quota_exceeded"  # free_videos_per_day = 2
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "style": "nope"})).status_code == 422
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": "00000000-0000-0000-0000-000000000000"})).status_code == 404
    assert (await client.post("/v1/video/render", json={"content_id": cid})).status_code == 401
    # a bonus credit (from a rewarded ad) pays for one more
    async with db.get_sessionmaker()() as s:
        from app.models import Device
        d = (await s.execute(select(Device).where(Device.device_id == "device-vid-0000003"))).scalar_one()
        d.bonus_credits = 1
        await s.commit()
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "style": "sad_rain"})).status_code == 200
    assert (await client.get("/v1/generate/quota", headers=h)).json()["bonus_credits"] == 0


async def test_content_types_and_private_content_rules(client):
    a, b = await register(client, "device-vid-00000A1"), await register(client, "device-vid-00000B1")
    mine = (await client.post("/v1/generate/name-shayari", headers=a, json={"name": "आरती", "mood": "romantic"})).json()["content"]["id"]
    assert (await client.post("/v1/video/render", headers=b, json={"content_id": mine})).status_code == 404  # someone else's private shayari
    vid = (await client.post("/v1/video/render", headers=a, json={"content_id": mine})).json()  # own name-shayari -> video
    assert vid["style"] == "romantic_rose"
    assert (await wait_ready(client, a, vid["id"]))["status"] == "ready"
    assert (await client.get(f"/v1/video/{vid['id']}", headers=b)).status_code == 404  # videos are private to the device too
    story = (await client.post("/v1/generate/story", headers=a, json={"idea": "दादी का संदूक"})).json()["content"]["id"]
    assert (await client.post("/v1/video/render", headers=b, json={"content_id": story})).status_code == 404  # someone else's private story
    sv = await client.post("/v1/video/render", headers=a, json={"content_id": story})  # own story -> a short teaser video
    assert sv.status_code == 200 and (await wait_ready(client, a, sv.json()["id"]))["status"] == "ready"


async def test_failed_render_is_refunded_and_can_be_retried(client, monkeypatch):
    h = await register(client, "device-vid-0000004")
    cid = await a_shayari(client, h)
    real = V.render_sync_ex

    def boom(*a, **k):
        raise V.RenderError("ffmpeg exploded")

    monkeypatch.setattr(V, "render_sync_ex", boom)
    vid = (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()["id"]
    v = await wait_ready(client, h, vid)
    assert v["status"] == "failed" and v["url"] is None and v["error"] == "render_failed"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["video_free_left"] == 2  # quota given back
    monkeypatch.setattr(V, "render_sync_ex", real)
    again = (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()
    assert again["id"] == vid  # same row reused
    assert (await wait_ready(client, h, vid))["status"] == "ready"


async def test_stale_job_is_failed_and_refunded(client):
    h = await register(client, "device-vid-0000005")
    cid = await a_shayari(client, h)
    async with db.get_sessionmaker()() as s:
        from app.models import Device
        d = (await s.execute(select(Device).where(Device.device_id == "device-vid-0000005"))).scalar_one()
        v = Video(device_id=d.id, content_id=__import__("uuid").UUID(cid), style="love_sunset", status="rendering", created_at=utcnow() - timedelta(minutes=10))
        s.add(v)
        await s.flush()
        s.add(Generation(device_id=d.id, kind="video", input_text=str(v.id), mood="love", outcome="ok"))
        await s.commit()
        vid = str(v.id)
    assert (await client.get("/v1/generate/quota", headers=h)).json()["video_free_left"] == 1
    assert (await client.get(f"/v1/video/{vid}", headers=h)).json()["status"] == "failed"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["video_free_left"] == 2


async def test_watermark_for_free_not_for_premium(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "video_watermark_text", "कहानी ऐप")
    monkeypatch.setattr(get_settings(), "play_subscription_ids", "adfree_monthly")
    a, b = await register(client, "device-vid-00000A2"), await register(client, "device-vid-00000B2")
    cid = await a_shayari(client, a)
    assert (await client.post("/v1/video/render", headers=a, json={"content_id": cid})).json()["watermark"] is True
    P.set_verifier(FakeVerifier({"tok-vid-prem-0001": sub()}))
    await client.post("/v1/premium/verify", headers=b, json={"product_id": "adfree_monthly", "purchase_token": "tok-vid-prem-0001"})
    assert (await client.post("/v1/video/render", headers=b, json={"content_id": cid})).json()["watermark"] is False
    assert (await client.get("/v1/generate/quota", headers=b)).json()["video_free_per_day"] == get_settings().premium_videos_per_day


async def test_cleanup_old_files_and_rerender(client):
    h = await register(client, "device-vid-0000006")
    cid = await a_shayari(client, h)
    vid = (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()["id"]
    await wait_ready(client, h, vid)
    path = Path(get_settings().media_dir) / "videos" / f"{vid}.mp4"
    assert path.exists()
    async with db.get_sessionmaker()() as s:
        v = await s.get(Video, __import__("uuid").UUID(vid))
        v.finished_at = utcnow() - timedelta(days=30)
        await s.commit()
        assert (await V.cleanup_old(s)) == {"expired": 1}
    assert not path.exists()
    assert (await client.get(f"/v1/video/{vid}", headers=h)).json()["status"] == "expired"
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()["id"] == vid
    assert (await wait_ready(client, h, vid))["status"] == "ready" and path.exists()


async def test_admin_health_and_service_unavailable(client, monkeypatch):
    assert (await client.get("/v1/admin/video/health")).status_code == 403
    health = (await client.get("/v1/admin/video/health", headers=ADM)).json()
    assert health["ok"] is True and health["raqm"] is True and health["sample_bytes"] > 1000
    h = await register(client, "device-vid-0000007")
    cid = await a_shayari(client, h)
    monkeypatch.setattr(get_settings(), "ffmpeg_path", "definitely-not-installed")
    r = await client.post("/v1/video/render", headers=h, json={"content_id": cid})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "video_unavailable"
    assert (await client.get("/v1/config", headers=h)).json()["video"]["enabled"] is False
    assert (await client.get("/v1/admin/video/health", headers=ADM)).json()["ok"] is False


def test_layout_handles_long_text_and_many_lines():
    style = V.STYLES["love_sunset"]
    long_text = "\n".join(f"यह एक बहुत लंबी शायरी की पंक्ति नंबर {i} जो काफ़ी लंबी है और कई शब्दों से बनी है" for i in range(9))
    font, groups, lh = V._layout(style, long_text, 720, 1280)
    assert sum(len(g) for g in groups) * lh <= int(1280 * 0.52)  # never runs off the frame
    assert groups[-1][-1].endswith("…")  # and tells the reader it was cut
    assert len(V._merge_groups(groups)) <= 6
    short = V._layout(style, "दो पंक्तियाँ\nबस इतनी", 720, 1280)
    assert not short[1][-1][-1].endswith("…") and short[0].size > 60  # normal shayari keeps a big font
