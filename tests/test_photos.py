import asyncio
import io
import json
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw, ImageStat
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import Photo, Video
from app.services import photos as P
from app.services import video as V
from tests.conftest import register

ADM = {"X-Admin-Key": "adm"}
needs_video = pytest.mark.skipif(not V.video_ready(), reason="ffmpeg / fonts / raqm not available here")


def make_jpeg(w=1200, h=2000, base=(150, 90, 110), fmt="JPEG") -> bytes:
    img = Image.linear_gradient("L").resize((w, h)).convert("RGB")
    img = Image.blend(img, Image.new("RGB", (w, h), base), 0.6)
    d = ImageDraw.Draw(img)
    for i in range(14):  # texture so it is not a flat colour
        d.ellipse((i * 80, i * 130, i * 80 + 260, i * 130 + 260), outline=(255, 230, 200), width=6)
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    P._cache.clear()
    s = get_settings()
    monkeypatch.setattr(s, "pexels_api_key", "")
    monkeypatch.setattr(s, "pixabay_api_key", "")
    monkeypatch.setattr(s, "video_seconds", 2)
    monkeypatch.setattr(s, "free_videos_per_day", 5)
    monkeypatch.setattr(s, "public_base_url", "http://t")


def install_providers(monkeypatch, pexels=None, pixabay=None, files=None):
    """Mock Pexels + Pixabay + image CDN. `pexels` / `pixabay` are the JSON bodies; `files` maps URL -> bytes."""
    s = get_settings()
    monkeypatch.setattr(s, "pexels_api_key", "pk" if pexels is not None else "")
    monkeypatch.setattr(s, "pixabay_api_key", "xk" if pixabay is not None else "")
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.host == "api.pexels.com":
            assert req.headers["authorization"] == "pk"
            return httpx.Response(200, json=pexels)
        if req.url.host == "pixabay.com" and req.url.path == "/api/":
            assert req.url.params["safesearch"] == "true" and req.url.params["key"] == "xk"
            return httpx.Response(200, json=pixabay)
        if str(req.url) in (files or {}):
            return httpx.Response(200, content=files[str(req.url)])
        return httpx.Response(404)

    monkeypatch.setattr(P, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return calls


def px(i, alt="red roses on a table", w=1200, h=2000, who="Jane Doe"):
    return {"id": i, "width": w, "height": h, "url": f"https://www.pexels.com/photo/{i}/", "photographer": who,
            "photographer_url": f"https://www.pexels.com/@{i}", "alt": alt, "src": {"original": f"https://images.pexels.com/{i}.jpg"}}


# ---------- filters ------------------------------------------------------------------------------------------------

def test_blocked_reason():
    assert P.blocked_reason("red roses on a table") is None
    assert P.blocked_reason("Mickey Mouse cartoon").startswith("ip:")
    assert P.blocked_reason("Nike shoes logo").startswith("ip:")
    assert P.blocked_reason("beautiful woman smiling").startswith("people:")
    assert P.blocked_reason("beautiful woman smiling", allow_people=True) is None
    assert P.blocked_reason("naked body").startswith("unsafe:")
    assert P.blocked_reason("pokemon pikachu illustration", allow_people=True).startswith("ip:")


def test_process_download_quality_gate():
    ok, w, h = P.process_download(make_jpeg(), min_w=1080, min_h=1600)
    assert (w, h) == (1200, 2000) and ok[:2] == b"\xff\xd8"
    with pytest.raises(P.PhotoError, match="too small"):
        P.process_download(make_jpeg(600, 1000), min_w=1080, min_h=1600)
    with pytest.raises(P.PhotoError, match="aspect"):
        P.process_download(make_jpeg(2000, 1500), min_w=1000, min_h=1000)
    black = io.BytesIO()
    Image.new("RGB", (1200, 2000), (3, 3, 3)).save(black, "JPEG")
    with pytest.raises(P.PhotoError, match="dark"):
        P.process_download(black.getvalue(), min_w=1080, min_h=1600)
    with pytest.raises(P.PhotoError, match="unreadable"):
        P.process_download(b"not an image", min_w=1, min_h=1)
    big, bw, bh = P.process_download(make_jpeg(3200, 5400), min_w=1080, min_h=1600)  # shrunk to a sane size, same aspect
    assert max(bw, bh) == 2800 and abs(bw / bh - 3200 / 5400) < 0.01 and len(big) < 3_000_000


def test_credit_text():
    p = Photo(provider="pexels", provider_id="1", theme="love", query="q", kind="photo", width=1, height=1, file_name="x", source_url="https://p/1",
              creator_name="Jane Doe")
    assert P.credit_for(p) == ("Photo: Jane Doe / Pexels", "https://p/1")
    p.creator_name = "Иван"  # the bundled font cannot draw it: credit the site only (the full name still lives in the DB / API)
    assert P.credit_for(p)[0] == "Photo: Pexels"
    p.provider, p.kind, p.creator_name = "pixabay", "illustration", "x_y-1"
    assert P.credit_for(p)[0] == "Image: x_y-1 / Pixabay"


# ---------- fetching -----------------------------------------------------------------------------------------------

async def test_fetch_theme_keeps_only_good_photos_with_provenance(client, monkeypatch):
    files = {
        "https://images.pexels.com/1.jpg": make_jpeg(),
        "https://images.pexels.com/2.jpg": make_jpeg(600, 1000),  # too small
        "https://images.pexels.com/5.jpg": make_jpeg(),
        "https://images.pexels.com/6.jpg": make_jpeg(),
    }
    body = {"photos": [px(1), px(2), px(3, alt="woman holding roses"), px(4, alt="Disney castle"), px(5, who="Raj Patel"), px(1), px(6, alt="")]}
    install_providers(monkeypatch, pexels=body, files=files)
    async with db.get_sessionmaker()() as s:
        res = await P.fetch_theme(s, "romantic", limit=10)
        assert res["added"] == 3 and res["rejected"] >= 3  # ids 1, 5, 6 kept; small + woman + Disney rejected
        rows = (await s.execute(select(Photo).order_by(Photo.provider_id))).scalars().all()
    assert [r.provider_id for r in rows] == ["1", "5", "6"]
    r = next(x for x in rows if x.provider_id == "5")
    assert (r.provider, r.theme, r.kind, r.creator_name, r.source_url) == ("pexels", "romantic", "photo", "Raj Patel", "https://www.pexels.com/photo/5/")
    assert (Path(get_settings().media_dir) / "photos" / "pexels_5.jpg").is_file()
    # a second run finds nothing new (the same ids come back from the 24h cache / DB): no duplicates, no extra downloads
    async with db.get_sessionmaker()() as s:
        again = await P.fetch_theme(s, "romantic", limit=10)
        assert again["added"] == 0 and again["duplicates"] >= 3
        assert (await s.execute(select(Photo))).scalars().all().__len__() == 3


async def test_pixabay_cartoons_and_limits(client, monkeypatch):
    hit = lambda i, tags="cartoon, castle, fairy tale", **k: {  # noqa: E731
        "id": i, "pageURL": f"https://pixabay.com/illustrations/x-{i}/", "tags": tags, "imageWidth": 3000, "imageHeight": 4500,
        "largeImageURL": f"https://pixabay.com/get/{i}_1280.jpg", "user": "artist_one", "user_id": 77, **k}
    files = {f"https://pixabay.com/get/{i}_1280.jpg": make_jpeg(853, 1280) for i in (1, 2, 3)}
    install_providers(monkeypatch, pixabay={"hits": [hit(1), hit(2, tags="mickey mouse, cartoon"), hit(3)]}, files=files)
    async with db.get_sessionmaker()() as s:
        res = await P.fetch_theme(s, "cartoon", limit=5)
        assert res["providers"] == ["pixabay"] and res["added"] == 2  # Pixabay's 1280px files are accepted for illustrations only
        rows = (await s.execute(select(Photo))).scalars().all()
    assert {r.provider_id for r in rows} == {"1", "3"} and all(r.kind == "illustration" and r.creator_name == "artist_one" for r in rows)
    assert rows[0].creator_url == "https://pixabay.com/users/artist_one-77/"
    # limit is honoured
    async with db.get_sessionmaker()() as s:
        P._cache.clear()
        await s.execute(Photo.__table__.delete())
        await s.commit()
        assert (await P.fetch_theme(s, "cartoon", limit=1))["added"] == 1


async def test_pixabay_small_file_is_not_enough_for_photos(client, monkeypatch):
    # a 1280px file passes for illustrations, but a regular theme asks Pexels first and Pixabay only keeps what meets pixabay_min_height
    hit = {"id": 9, "pageURL": "https://pixabay.com/photos/x-9/", "tags": "rose, flower", "imageWidth": 4000, "imageHeight": 6000,
           "largeImageURL": "https://pixabay.com/get/9_1280.jpg", "user": "u", "user_id": 1}
    install_providers(monkeypatch, pixabay={"hits": [hit]}, files={"https://pixabay.com/get/9_1280.jpg": make_jpeg(600, 900)})
    async with db.get_sessionmaker()() as s:
        res = await P.fetch_theme(s, "love", limit=3)
        assert res["added"] == 0 and res["rejected"] >= 1


async def test_no_keys_and_provider_failures_are_harmless(client, monkeypatch):
    async with db.get_sessionmaker()() as s:
        assert (await P.fetch_theme(s, "sad"))["note"].startswith("no API key")
        assert await P.top_up(s) and all(r["added"] == 0 for r in await P.top_up(s))
    s_ = get_settings()
    monkeypatch.setattr(s_, "pexels_api_key", "pk")
    monkeypatch.setattr(P, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    async with db.get_sessionmaker()() as s:
        res = await P.fetch_theme(s, "sad", limit=3)
        assert res["added"] == 0 and res["errors"] >= 1  # outage: no exception, just nothing new


async def test_admin_endpoints(client, monkeypatch):
    assert (await client.post("/v1/admin/photos/fetch", headers=ADM)).status_code == 409  # no keys
    install_providers(monkeypatch, pexels={"photos": [px(1), px(2)]}, files={f"https://images.pexels.com/{i}.jpg": make_jpeg() for i in (1, 2)})
    assert (await client.post("/v1/admin/photos/fetch", headers=ADM, params={"theme": "bad"})).status_code == 422
    r = await client.post("/v1/admin/photos/fetch", headers=ADM, params={"theme": "love", "count": 2})
    assert r.status_code == 200 and r.json()[0]["added"] == 2
    lib = (await client.get("/v1/admin/photos", headers=ADM, params={"theme": "love"})).json()
    assert lib["themes"]["love"]["active"] == 2 and lib["providers"] == ["pexels"] and lib["items"][0]["source_url"].startswith("https://www.pexels.com")
    pid = lib["items"][0]["id"]
    assert (await client.post(f"/v1/admin/photos/{pid}/status", headers=ADM, params={"status": "rejected"})).json()["status"] == "rejected"
    assert (await client.get("/v1/admin/photos", headers=ADM, params={"theme": "love"})).json()["themes"]["love"] == {"active": 1, "rejected": 1}
    assert (await client.get("/v1/admin/photos")).status_code in (401, 403)


# ---------- rendering ----------------------------------------------------------------------------------------------

def frame(path: Path, t: float) -> Image.Image:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
                         capture_output=True, check=True).stdout
    return Image.open(io.BytesIO(out)).convert("RGB")


@needs_video
def test_photo_render_zooms_stays_readable_and_shows_credit(tmp_path):
    src = tmp_path / "p.jpg"
    src.write_bytes(make_jpeg(1200, 2000, base=(240, 240, 240)))  # a very bright photo: the scrim must darken it
    out = tmp_path / "o.mp4"
    size, used = V.render_sync_ex("ज़िंदगी का हर पल\nतुम्हारे नाम", "love_sunset", out, seconds=4, photo=src, credit="Photo: Jane Doe / Pexels")
    assert used and 20_000 < size < 4_000_000
    a, b = frame(out, 0.9), frame(out, 2.9)
    strip = lambda im: im.crop((0, 40, 720, 120))  # noqa: E731  top strip: no text there, only the photo
    from PIL import ImageChops
    moved = ImageStat.Stat(ImageChops.difference(strip(a), strip(b)).convert("L")).mean[0]
    assert moved > 0.5, "photo should slowly move (Ken Burns)"
    assert ImageStat.Stat(a.convert("L")).mean[0] < 150  # bright source, readable output
    text_band = ImageStat.Stat(b.crop((60, 440, 660, 700)).convert("L"))
    assert text_band.extrema[0][1] > 230  # white text is present and bright
    bottom = ImageStat.Stat(b.crop((100, 1240, 620, 1275)).convert("L")).extrema[0][1]
    assert bottom > 60  # credit line drawn
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)], capture_output=True, text=True, check=True).stdout)
    assert [s["codec_type"] for s in probe["streams"]] == ["video"] and probe["streams"][0]["height"] == 1280


@needs_video
def test_missing_or_corrupt_photo_falls_back_to_gradient(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"garbage")
    for photo in (bad, tmp_path / "nope.jpg"):
        size, used = V.render_sync_ex("दिल की बात", "sad_rain", tmp_path / "o.mp4", seconds=2, photo=photo, credit="Photo: X / Pexels")
        assert not used and size > 5_000


@needs_video
def test_low_resolution_photo_is_never_zoomed_beyond_its_pixels(tmp_path):
    src = tmp_path / "small.jpg"
    src.write_bytes(make_jpeg(720, 1280))
    _, zoom = V._photo_background(src, V.STYLES["love_sunset"], 720, 1280)
    assert zoom == 1.0
    src.write_bytes(make_jpeg(1440, 2560))
    assert V._photo_background(src, V.STYLES["love_sunset"], 720, 1280)[1] == 1.10


def test_story_teaser():
    from app.models import Content
    c = Content(type="kahani", body="x", meta={"summary": "रात गहरी थी। दादी ने संदूक खोला। अंदर एक पुरानी चिट्ठी थी जिसमें सालों पुराना राज़ छिपा था। आगे क्या हुआ?"})
    t = V.story_teaser(c, 60)
    assert len(t) <= 60 and t.startswith("रात गहरी थी।")
    c2 = Content(type="kahani", body="बहुत " * 100, meta={})
    t2 = V.story_teaser(c2, 50)
    assert len(t2) <= 50 and t2.endswith("…")


# ---------- API ----------------------------------------------------------------------------------------------------

async def seed_photo(theme="love", pid="seed1", provider="pexels", **kw) -> Photo:
    d = Path(get_settings().media_dir) / "photos"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{provider}_{pid}.jpg").write_bytes(make_jpeg())
    async with db.get_sessionmaker()() as s:
        p = Photo(provider=provider, provider_id=pid, theme=theme, query="q", kind="photo", width=1200, height=2000,
                  file_name=f"{provider}_{pid}.jpg", source_url=f"https://www.pexels.com/photo/{pid}/", creator_name="Jane Doe", **kw)
        s.add(p)
        await s.commit()
        await s.refresh(p)
        return p


async def wait_ready(client, h, vid, timeout=90):
    for _ in range(int(timeout / 0.25)):
        v = (await client.get(f"/v1/video/{vid}", headers=h)).json()
        if v["status"] in ("ready", "failed"):
            return v
        await asyncio.sleep(0.25)
    raise AssertionError("render did not finish")


async def shayari_id(client, h, mood="love"):
    await client.post("/v1/admin/daily/generate", headers=ADM, params={"per_mood": 3})
    items = (await client.get("/v1/feed", headers=h, params={"mood": mood})).json()["items"]
    return next(i for i in items if i["type"] == "shayari")["id"]


@needs_video
async def test_api_photo_background_credit_and_variants(client):
    h = await register(client, "device-photo-000001")
    cid = await shayari_id(client, h)
    # empty library: a plain gradient video, and asking again does not charge again
    g = (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()
    assert g["background"] == "gradient" and g["credit"] is None
    assert (await wait_ready(client, h, g["id"]))["status"] == "ready"
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()["id"] == g["id"]

    photo = await seed_photo("love")
    r = (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()
    assert r["id"] != g["id"] and r["background"] == "photo" and r["credit"] == "Photo: Jane Doe / Pexels"
    assert r["credit_url"] == "https://www.pexels.com/photo/seed1/"
    v = await wait_ready(client, h, r["id"])
    assert v["status"] == "ready" and v["background"] == "photo" and v["size_bytes"] > 20_000
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()["id"] == r["id"]  # reuse
    # an explicit gradient request still gets the gradient video
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "background": "gradient"})).json()["id"] == g["id"]
    # another theme with no photos yet -> gradient (reused), a theme with photos -> its own video
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "theme": "god"})).json()["id"] == g["id"]
    await seed_photo("god", "seed2")
    other = (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "theme": "god"})).json()
    assert other["id"] not in (g["id"], r["id"]) and other["background"] == "photo"
    # usage is counted, bad input rejected
    async with db.get_sessionmaker()() as s:
        assert (await s.get(Photo, photo.id)).used_count == 1
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "theme": "zzz"})).status_code == 422
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "background": "zzz"})).status_code == 422
    themes = (await client.get("/v1/video/themes", headers=h)).json()
    assert themes["themes"] == ["romantic", "sad", "god", "love", "cartoon"] and {c["name"] for c in themes["credits"]} == {"Pexels", "Pixabay"}


@needs_video
async def test_rejected_photo_is_not_picked_and_missing_file_degrades(client):
    h = await register(client, "device-photo-000002")
    cid = await shayari_id(client, h)
    p = await seed_photo("love", "gone")
    async with db.get_sessionmaker()() as s:
        (await s.get(Photo, p.id)).status = "rejected"
        await s.commit()
    assert (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()["background"] == "gradient"
    # active photo whose file vanished from disk: video is still delivered, with no false credit
    p2 = await seed_photo("sad", "lost")
    (Path(get_settings().media_dir) / "photos" / "pexels_lost.jpg").unlink()
    r = (await client.post("/v1/video/render", headers=h, json={"content_id": cid, "theme": "sad"})).json()
    assert r["background"] == "gradient"  # pick_photo skips photos whose file is gone
    assert p2.id  # (row stays; an admin can reject it)


@needs_video
async def test_corrupt_photo_still_gives_a_video_without_credit(client):
    h = await register(client, "device-photo-000003")
    cid = await shayari_id(client, h)
    p = await seed_photo("love", "corrupt")
    (Path(get_settings().media_dir) / "photos" / "pexels_corrupt.jpg").write_bytes(b"garbage")
    r = (await client.post("/v1/video/render", headers=h, json={"content_id": cid})).json()
    assert r["credit"] == "Photo: Jane Doe / Pexels"  # promised at request time ...
    v = await wait_ready(client, h, r["id"])
    assert v["status"] == "ready" and v["background"] == "gradient" and v["credit"] is None  # ... and withdrawn: no photo was used
    async with db.get_sessionmaker()() as s:
        assert (await s.get(Photo, p.id)).status == "rejected"  # and it is never picked again


@needs_video
async def test_kahani_episode_video_uses_teaser_and_respects_locks(client):
    from datetime import date
    h = await register(client, "device-photo-000004")
    d0 = date.today() - timedelta(days=10)
    sid = (await client.post("/v1/admin/series", headers=ADM, json={"mood": "love", "total_episodes": 4, "release_date": d0.isoformat()})).json()["series_id"]
    for i in range(1, 4):
        await client.post(f"/v1/admin/series/{sid}/next-episode", headers=ADM, params={"release_date": (d0 + timedelta(days=i)).isoformat()})
    eps = (await client.get(f"/v1/series/{sid}/episodes", headers=h)).json()
    assert [e["locked"] for e in eps][:3] == [False, False, True]
    free, locked = eps[0]["id"], eps[2]["id"]
    r = await client.post("/v1/video/render", headers=h, json={"content_id": free})
    assert r.status_code == 200
    assert (await wait_ready(client, h, r.json()["id"]))["status"] == "ready"
    lk = await client.post("/v1/video/render", headers=h, json={"content_id": locked})
    assert lk.status_code == 403 and lk.json()["detail"]["code"] == "locked"  # a locked episode cannot be turned into a free teaser


async def test_photos_are_not_publicly_served(client):
    await seed_photo("love", "private1")
    assert (await client.get("/media/photos/pexels_private1.jpg")).status_code == 404
