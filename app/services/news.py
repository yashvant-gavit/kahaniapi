"""Trending news -> image cards.

    GNews (headlines)  ->  safety filter  ->  Claude Haiku rewrites headline/summary in short Hindi + picks photo keywords
        ->  licensed stock photo for those keywords (Pexels/Pixabay library)  ->  Pillow card  ->  /media/news/<id>.jpg

Two deliberate choices:
  * The news API's own `image` field is NOT used: it is the publisher's copyrighted photo. Cards use a licensed stock photo
    that matches the story's subject (or a plain gradient when none is found).
  * The headline on the card is our own short rewrite, and the original source name + a link are always kept with the card.
"""
import asyncio
import hashlib
import logging
import re
import time
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.models import NewsCard, utcnow
from app.services import news_card as card_mod
from app.services import photos as photos_svc
from app.services.llm import get_llm

log = logging.getLogger(__name__)

CATEGORIES = tuple(card_mod.CATEGORY_LABEL)  # general world nation business technology entertainment sports science health
FORMATS = tuple(card_mod.FORMATS)

FALLBACK_KEYWORDS = {
    "general": ["newspaper desk", "city skyline"], "world": ["world globe map", "airport runway"], "nation": ["indian parliament building", "india gate"],
    "business": ["stock market chart", "office skyscrapers"], "technology": ["circuit board", "data center"],
    "entertainment": ["cinema hall seats", "stage lights"], "sports": ["stadium lights", "cricket ground"],
    "science": ["laboratory equipment", "night sky stars"], "health": ["medical stethoscope", "green vegetables"],
}

# Stories we do not turn into cheerful social cards: deaths, crime, violence, communal/terror news. Substrings for Devanagari,
# word boundaries for English.
_SENSITIVE = re.compile(
    "|".join([
        "मौत", "मृत", "हत्या", "दुष्कर्म", "बलात्कार", "आतंक", "हमला", "दंगा", "सांप्रदायिक", "लाश", "ख़ुदकुशी", "खुदकुशी", "आत्महत्या",
        "एनकाउंटर", "धमाका", "विस्फोट", "हादसा", "दुर्घटना", "शव", "यौन", "छेड़छाड़", "गोलीबारी", "जान\\s*गंवा", "मारा\\s*गया", "मार\\s*डाला",
        r"\b(?:killed|kills|dead|death|dies|died|murder\w*|rape\w*|terror\w*|attack\w*|riot\w*|blast|suicide|shot|assault\w*|abuse\w*|massacre|lynch\w*)\b",
    ]),
    re.IGNORECASE,
)


class NewsError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Article:
    title: str
    description: str
    url: str
    source_name: str
    source_url: str
    published_at: datetime | None


def is_sensitive(a: Article) -> bool:
    return bool(_SENSITIVE.search(f"{a.title} {a.description}"))


def url_hash(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()


def _client() -> httpx.AsyncClient:  # tests replace this to inject a mock transport
    return httpx.AsyncClient(timeout=15)


def _parse_dt(v: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((v or "").replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


# ---------- provider: GNews ----------------------------------------------------------------------------------------

_cache: dict[tuple, tuple[float, list[Article]]] = {}


async def _fetch_gnews(category: str) -> list[Article]:
    s = get_settings()
    params = {"category": category, "lang": s.news_lang, "country": s.news_country, "max": 10, "apikey": s.gnews_api_key}
    try:
        async with _client() as c:
            r = await c.get("https://gnews.io/api/v4/top-headlines", params=params)
    except httpx.HTTPError as e:
        raise NewsError("provider_error", f"news provider unreachable: {type(e).__name__}") from e
    if r.status_code in (401, 403):
        raise NewsError("provider_auth", "GNEWS_API_KEY rejected (or daily quota used up)")
    if r.status_code == 429:
        raise NewsError("provider_quota", "news provider rate limit")
    if r.status_code != 200:
        raise NewsError("provider_error", f"news provider returned {r.status_code}")
    out, seen = [], set()
    for a in r.json().get("articles", []):
        title, url = (a.get("title") or "").strip(), (a.get("url") or "").strip()
        if not title or not url or url in seen:
            continue
        seen.add(url)
        src = a.get("source") or {}
        out.append(Article(title, (a.get("description") or "").strip(), url, (src.get("name") or "").strip(), (src.get("url") or "").strip(),
                           _parse_dt(a.get("publishedAt"))))  # a.get("image") is deliberately ignored (publisher copyright)
    return out


async def trending(category: str = "general", limit: int = 5) -> list[Article]:
    """Today's top headlines minus sensitive stories. Cached so the provider's daily request quota is not burnt per user."""
    s = get_settings()
    if not s.gnews_api_key:
        raise NewsError("unavailable", "no GNEWS_API_KEY configured")
    key = (category, s.news_lang, s.news_country)
    hit = _cache.get(key)
    fresh = hit is not None and time.monotonic() - hit[0] < s.news_cache_minutes * 60
    if not fresh:
        try:
            _cache[key] = (time.monotonic(), await _fetch_gnews(category))
        except NewsError:
            if hit is None:
                raise
            log.warning("news provider failed, serving the stale list for %s", category)  # an old list beats an error page
    return [a for a in _cache[key][1] if not is_sensitive(a)][:limit]


# ---------- text: headline / summary / photo keywords --------------------------------------------------------------

def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-।.") + "…"


async def write_text(a: Article, category: str) -> tuple[str, str, list[str]]:
    """Short punchy headline + one-line summary + photo keywords. Falls back to clipped source text if the LLM fails."""
    try:
        t = await get_llm().news_card(a.title, a.description, category)
        headline, summary = _clip(t.headline, 70), _clip(t.summary, 110)
        kws = [k for k in t.keywords if k and not photos_svc.blocked_reason(k)]
    except Exception:  # noqa: BLE001  LLM down / bad JSON
        log.exception("news_card LLM failed")
        headline, summary, kws = "", "", []
    if not headline:
        headline, summary = _clip(a.title, 70), _clip(a.description, 110)
    return headline, summary, (kws or FALLBACK_KEYWORDS.get(category, FALLBACK_KEYWORDS["general"]))[:3]


# ---------- card generation ----------------------------------------------------------------------------------------

_sems: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _sems:
        _sems[loop] = asyncio.Semaphore(max(1, get_settings().news_max_concurrent))
    return _sems[loop]


def news_root() -> Path:
    return Path(get_settings().media_dir) / "news"


def image_url(card: NewsCard) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/media/news/{card.file_name}"


async def ensure_card(a: Article, fmt: str, category: str) -> NewsCard | None:
    """Existing card for (article, format) or a freshly generated one. Never raises: a failed story is just skipped."""
    h = url_hash(a.url)
    try:
        async with _sem(), get_sessionmaker()() as s:
            row = (await s.execute(select(NewsCard).where(NewsCard.url_hash == h, NewsCard.fmt == fmt))).scalars().first()
            if row is not None and (news_root() / row.file_name).is_file():
                return row
            if row is not None:  # image file was cleaned up: rebuild it on the same row
                await s.delete(row)
                await s.commit()
            headline, summary, kws = await write_text(a, category)
            photo = await photos_svc.find_for_query(s, kws, variant=int(h[:6], 16))
            credit, credit_url = photos_svc.credit_for(photo) if photo else (None, None)
            card_id = uuid.uuid4()
            name = f"{card_id}.jpg"
            _, used = await asyncio.to_thread(
                card_mod.render_card, headline=headline, summary=summary, source=a.source_name, category=category,
                photo=photos_svc.photo_path(photo) if photo else None, credit=credit or "", fmt=fmt, out=news_root() / name,
            )
            if photo is not None and not used:  # unreadable photo: reject it and claim no credit
                photo.status, credit, credit_url, photo = "rejected", None, None, None
            row = NewsCard(
                id=card_id, url_hash=h, fmt=fmt, category=category, headline=headline, summary=summary, source_name=a.source_name[:120],
                source_url=a.url[:500], published_at=a.published_at, photo_id=photo.id if photo else None,
                credit=credit, credit_url=credit_url, file_name=name,
            )
            s.add(row)
            try:
                await s.commit()
            except IntegrityError:  # a parallel request made the same card first: use theirs, drop our file
                await s.rollback()
                (news_root() / name).unlink(missing_ok=True)
                return (await s.execute(select(NewsCard).where(NewsCard.url_hash == h, NewsCard.fmt == fmt))).scalars().first()
            return row
    except Exception:  # noqa: BLE001
        log.exception("news card failed for %s", a.url)
        return None


async def trending_cards(category: str = "general", fmt: str = "portrait", limit: int = 3) -> list[NewsCard]:
    """The main entry point: today's top stories as ready-made cards (generated in parallel, cached)."""
    articles = await trending(category, limit)
    cards = await asyncio.gather(*(ensure_card(a, fmt, category) for a in articles))
    return [c for c in cards if c is not None]


async def cleanup_old(session: AsyncSession) -> dict:
    cutoff = utcnow() - timedelta(days=get_settings().news_retention_days)
    rows = list((await session.execute(select(NewsCard).where(NewsCard.created_at < cutoff))).scalars())
    for r in rows:
        (news_root() / r.file_name).unlink(missing_ok=True)
    if rows:
        await session.execute(delete(NewsCard).where(NewsCard.id.in_([r.id for r in rows])))
        await session.commit()
    return {"deleted": len(rows)}
