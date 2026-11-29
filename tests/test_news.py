import asyncio
import io
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageStat
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import NewsCard, Photo, utcnow
from app.services import llm as llm_mod
from app.services import news as N
from app.services import news_card as C
from app.services import photos as P
from tests.conftest import register
from tests.test_photos import make_jpeg, px

pytestmark = pytest.mark.skipif(not C.FONTS["noto"].exists(), reason="fonts missing")


def art(i, title, desc="बैंकिंग शेयरों में खरीदारी से बाज़ार में उछाल दर्ज हुआ", **kw):
    return {"title": title, "description": desc, "url": f"https://news.example/{i}", "image": f"https://publisher-cdn.example/{i}.jpg",
            "publishedAt": "2026-11-29T05:30:00Z", "source": {"name": kw.get("source", "Dainik Bhaskar"), "url": "https://news.example"}}


STORIES = [
    art(1, "शेयर बाज़ार में तेज़ी, सेंसेक्स नए रिकॉर्ड स्तर पर पहुँचा"),
    art(2, "शहर में हत्या के बाद तनाव"),  # sensitive (Hindi)
    art(3, "Three killed in highway crash"),  # sensitive (English)
    art(4, "सरकार ने किसानों के लिए नई योजना शुरू की", source="समाचार एजेंसी"),
    art(5, "इसरो का नया सैटेलाइट सफलतापूर्वक लॉन्च"),
    art(1, "शेयर बाज़ार में तेज़ी (duplicate url)"),
]


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    N._cache.clear()
    P._cache.clear()
    s = get_settings()
    monkeypatch.setattr(s, "gnews_api_key", "")
    monkeypatch.setattr(s, "pexels_api_key", "")
    monkeypatch.setattr(s, "pixabay_api_key", "")
    monkeypatch.setattr(s, "public_base_url", "http://t")
    monkeypatch.setattr(s, "news_cache_minutes", 30)


def install(monkeypatch, *, gnews=None, status=200, stock=True):
    """Mock GNews + Pexels + stock CDN. Returns the list of requested URLs."""
    s = get_settings()
    monkeypatch.setattr(s, "gnews_api_key", "gk")
    if stock:
        monkeypatch.setattr(s, "pexels_api_key", "pk")
    calls: list[str] = []
    files = {f"https://images.pexels.com/{i}.jpg": make_jpeg(1200, 2000, base=(235, 235, 240)) for i in range(1, 9)}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.host == "gnews.io":
            assert req.url.path == "/api/v4/top-headlines" and req.url.params["apikey"] == "gk" and req.url.params["lang"] == "hi"
            return httpx.Response(status, json={"articles": STORIES if gnews is None else gnews})
        if req.url.host == "api.pexels.com":
            return httpx.Response(200, json={"photos": [px(i, alt="mountain landscape") for i in range(1, 9)]})
        if str(req.url) in files:
            return httpx.Response(200, content=files[str(req.url)])
        return httpx.Response(404)

    monkeypatch.setattr(N, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(P, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return calls


# ---------- units --------------------------------------------------------------------------------------------------

def test_sensitive_filter_and_safe_text():
    mk = lambda t, d="": N.Article(t, d, "u", "s", "", None)  # noqa: E731
    assert N.is_sensitive(mk("शहर में हत्या"))
    assert N.is_sensitive(mk("ok", "Police said three were killed"))
    assert N.is_sensitive(mk("Blast near market"))
    assert not N.is_sensitive(mk("शेयर बाज़ार में तेज़ी", "Sensex rises, banking stocks lead"))
    assert not N.is_sensitive(mk("Skills training", "A skilled worker"))  # 'kill' inside another word is fine
    t = C.safe_text("Dainik <b>Bhaskar</b> 日本")
    assert t.startswith("Dainik") and "<" not in t and ">" not in t and "日" not in t  # only glyphs the bundled fonts can draw
    assert C.safe_text("समाचार एजेंसी") == "समाचार एजेंसी" and len(C.safe_text("x" * 99)) == 40


@pytest.mark.parametrize("fmt", ["portrait", "square", "story"])
def test_card_sizes_and_plain_fallback(tmp_path, fmt):
    out = tmp_path / "c.jpg"
    size, used = C.render_card(headline="शेयर बाज़ार में तेज़ी", summary="एक पंक्ति", source="X", category="business", photo=None, credit="", fmt=fmt, out=out)
    assert not used and size > 5_000
    assert Image.open(out).size == C.FORMATS[fmt]


def test_bright_photo_stays_visible_on_top_and_dark_where_text_sits(tmp_path):
    src = tmp_path / "bright.jpg"
    src.write_bytes(make_jpeg(1200, 2000, base=(240, 240, 240)))
    out = tmp_path / "c.jpg"
    _, used = C.render_card(headline="शेयर बाज़ार में तेज़ी, सेंसेक्स नए रिकॉर्ड पर", summary="बैंकिंग शेयरों में खरीदारी से उछाल।", source="Dainik Bhaskar",
                            category="business", photo=src, credit="Photo: Jane Doe / Pexels", fmt="portrait", out=out)
    assert used
    img = Image.open(out).convert("L")
    top = ImageStat.Stat(img.crop((0, 250, 1080, 450))).mean[0]
    bottom = ImageStat.Stat(img.crop((0, 1150, 1080, 1350))).mean[0]
    assert top > 90, "photo must still be visible at the top (the gradient is subtle)"
    assert bottom < 90, "bottom (text zone) must be dark enough for white text"
    text_zone = img.crop((70, 620, 1010, 960))
    assert text_zone.getextrema()[1] > 240  # white headline is really there


def test_unreadable_photo_falls_back(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"garbage")
    _, used = C.render_card(headline="ख़बर", summary="", source="", category="general", photo=bad, credit="", fmt="square", out=tmp_path / "o.jpg")
    assert not used


# ---------- API ----------------------------------------------------------------------------------------------------

async def test_trending_cards_end_to_end(client, monkeypatch):
    calls = install(monkeypatch)
    h = await register(client, "device-news-000001")
    r = await client.get("/v1/news/trending", headers=h, params={"limit": 5})
    assert r.status_code == 200, r.text
    cards = r.json()
    # the Hindi + English sensitive stories and the duplicate URL are gone
    assert [c["source_url"] for c in cards] == ["https://news.example/1", "https://news.example/4", "https://news.example/5"]
    c0 = cards[0]
    assert c0["format"] == "portrait" and c0["category"] == "general" and c0["source_name"] == "Dainik Bhaskar"
    assert 0 < len(c0["headline"]) <= 70 and len(c0["headline"].split()) <= 8  # short, punchy
    assert c0["credit"].startswith("Photo: Jane Doe / Pexels") and c0["credit_url"].startswith("https://www.pexels.com")
    assert c0["published_at"].startswith("2026-11-29T05:30")

    # the card is a real, correctly sized JPEG at a working URL
    dl = await client.get(c0["image_url"].replace("http://t", ""))
    assert dl.status_code == 200 and dl.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(dl.content)).size == (1080, 1350)

    # publisher images are never requested (copyright): only GNews, Pexels and the stock CDN were contacted
    assert not any("publisher-cdn" in u for u in calls)
    assert {httpx.URL(u).host for u in calls} <= {"gnews.io", "api.pexels.com", "images.pexels.com"}

    # provenance: the stock photo is stored with its credit and linked from the card
    async with db.get_sessionmaker()() as s:
        row = (await s.execute(select(NewsCard).where(NewsCard.source_url == "https://news.example/1"))).scalar_one()
        photo = await s.get(Photo, row.photo_id)
        assert photo.provider == "pexels" and photo.theme == "news" and row.url_hash == N.url_hash("https://news.example/1")


async def test_cached_and_formats(client, monkeypatch):
    calls = install(monkeypatch)
    h = await register(client, "device-news-000002")
    first = (await client.get("/v1/news/trending", headers=h, params={"limit": 2})).json()
    gnews_calls = sum("gnews.io" in u for u in calls)
    again = (await client.get("/v1/news/trending", headers=h, params={"limit": 2})).json()
    assert [c["id"] for c in again] == [c["id"] for c in first]  # same cards, nothing regenerated
    assert sum("gnews.io" in u for u in calls) == gnews_calls == 1  # provider quota protected by the list cache
    sq = (await client.get("/v1/news/trending", headers=h, params={"limit": 1, "format": "square"})).json()
    assert sq[0]["format"] == "square" and sq[0]["id"] != first[0]["id"]
    img = await client.get(sq[0]["image_url"].replace("http://t", ""))
    assert Image.open(io.BytesIO(img.content)).size == (1080, 1080)


async def test_top_as_image_and_json(client, monkeypatch):
    install(monkeypatch)
    h = await register(client, "device-news-000003")
    r = await client.get("/v1/news/top", headers=h, params={"response": "image", "format": "story"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and Image.open(io.BytesIO(r.content)).size == (1080, 1920)
    j = (await client.get("/v1/news/top", headers=h, params={"category": "business"})).json()
    assert j["category"] == "business" and j["image_url"].endswith(".jpg")
    assert (await client.get("/v1/news/top", headers=h, params={"response": "xml"})).status_code == 422


async def test_without_stock_keys_card_still_made(client, monkeypatch):
    install(monkeypatch, stock=False)
    h = await register(client, "device-news-000004")
    c = (await client.get("/v1/news/trending", headers=h, params={"limit": 1})).json()[0]
    assert c["credit"] is None
    assert Image.open(io.BytesIO((await client.get(c["image_url"].replace("http://t", ""))).content)).size == (1080, 1350)


async def test_errors_validation_and_auth(client, monkeypatch):
    h = await register(client, "device-news-000005")
    r = await client.get("/v1/news/trending", headers=h)  # no GNEWS_API_KEY
    assert r.status_code == 503 and r.json()["detail"]["code"] == "news_unavailable"
    install(monkeypatch, status=401)
    r = await client.get("/v1/news/trending", headers=h)
    assert r.status_code == 502 and r.json()["detail"]["code"] == "news_provider_auth"
    assert (await client.get("/v1/news/trending", headers=h, params={"category": "gossip"})).status_code == 422
    assert (await client.get("/v1/news/trending", headers=h, params={"format": "wide"})).status_code == 422
    assert (await client.get("/v1/news/trending", headers=h, params={"limit": 9})).status_code == 422
    assert (await client.get("/v1/news/trending")).status_code == 401
    assert (await client.get("/v1/news/categories", headers=h)).json()["categories"][0] == {"id": "general", "label": "आज की ख़बर"}
    install(monkeypatch, gnews=[art(9, "Three killed in crash")])
    N._cache.clear()
    assert (await client.get("/v1/news/trending", headers=h)).json() == []  # only sensitive stories today -> empty, not an error
    assert (await client.get("/v1/news/top", headers=h)).status_code == 404


async def test_stale_list_beats_an_error(client, monkeypatch):
    install(monkeypatch)
    h = await register(client, "device-news-000006")
    assert len((await client.get("/v1/news/trending", headers=h, params={"limit": 2})).json()) == 2
    monkeypatch.setattr(get_settings(), "news_cache_minutes", 0)  # cache considered expired ...
    install(monkeypatch, status=500)  # ... and the provider is down
    r = await client.get("/v1/news/trending", headers=h, params={"limit": 2})
    assert r.status_code == 200 and len(r.json()) == 2


async def test_llm_failure_falls_back_to_clipped_source_text(client, monkeypatch):
    class Broken(llm_mod.FakeLLM):
        async def news_card(self, *a, **k):
            raise RuntimeError("llm down")

    llm_mod.set_llm(Broken())
    install(monkeypatch)
    h = await register(client, "device-news-000007")
    c = (await client.get("/v1/news/trending", headers=h, params={"limit": 1})).json()[0]
    assert c["headline"] == STORIES[0]["title"]  # short enough to keep whole; a long one would be clipped with "…"
    assert N._clip("शब्द " * 40, 70).endswith("…") and len(N._clip("शब्द " * 40, 70)) <= 70


async def test_llm_keywords_with_people_or_brands_are_dropped(client, monkeypatch):
    class Pushy(llm_mod.FakeLLM):
        async def news_card(self, title, description, category):
            return llm_mod.NewsText("छोटा शीर्षक", "एक पंक्ति", ["Disney princess", "smiling woman", "stock market chart"], "fake")

    llm_mod.set_llm(Pushy())
    h, kws = await register(client, "device-news-000008"), []
    orig = P.find_for_query

    async def spy(session, queries, **k):
        kws.extend(queries)
        return await orig(session, queries, **k)

    monkeypatch.setattr(P, "find_for_query", spy)
    install(monkeypatch)
    await client.get("/v1/news/trending", headers=h, params={"limit": 1})
    assert kws == ["stock market chart"]


async def test_different_stories_get_different_photos(client, monkeypatch):
    install(monkeypatch)
    h = await register(client, "device-news-000009")
    cards = (await client.get("/v1/news/trending", headers=h, params={"limit": 3})).json()
    assert len(cards) == 3 and len({c["credit_url"] for c in cards}) == 3  # same keywords, three different stock photos


async def test_parallel_requests_make_one_card(client, monkeypatch):
    install(monkeypatch)
    a = N.Article("शेयर बाज़ार में तेज़ी", "बाज़ार में उछाल", "https://news.example/par", "Src", "", None)
    got = await asyncio.gather(*(N.ensure_card(a, "portrait", "general") for _ in range(4)))
    assert all(g is not None for g in got) and len({g.id for g in got}) == 1
    async with db.get_sessionmaker()() as s:
        assert len((await s.execute(select(NewsCard))).scalars().all()) == 1
    assert len(list(N.news_root().glob("*.jpg"))) >= 1


async def test_cleanup_old_and_rebuild_after_file_loss(client, monkeypatch):
    install(monkeypatch)
    a = N.Article("शेयर बाज़ार में तेज़ी", "बाज़ार में उछाल", "https://news.example/old", "Src", "", None)
    card = await N.ensure_card(a, "portrait", "general")
    path = N.news_root() / card.file_name
    path.unlink()  # file vanished: the next request rebuilds it
    again = await N.ensure_card(a, "portrait", "general")
    assert (N.news_root() / again.file_name).is_file()
    async with db.get_sessionmaker()() as s:
        (await s.get(NewsCard, again.id)).created_at = utcnow() - timedelta(days=get_settings().news_retention_days + 1)
        await s.commit()
    async with db.get_sessionmaker()() as s:
        assert (await N.cleanup_old(s)) == {"deleted": 1}
    assert not (N.news_root() / again.file_name).exists()
