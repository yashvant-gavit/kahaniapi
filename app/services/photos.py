"""Stock photo library for video backgrounds (Pexels + Pixabay).

Why a library and not "search on every render":
  * Pixabay forbids permanent hotlinking and mass downloads, and asks for 24h caching of requests;
    Pexels has rate limits (200/hour). So a small daily job downloads a few new photos per theme to OUR disk and
    every render picks from that library.
  * Every photo keeps its provenance (provider, id, page URL, creator) so we can credit it and prove where it came from.

Quality gate: portrait only, minimum resolution, not almost-black/white, no people (best effort, configurable), no
known characters/brands/logos, nothing violent or adult. Nothing here ever raises into a request: no API keys or a
provider outage simply means the video falls back to the gradient background.
"""
import hashlib
import io
import logging
import re
import time
import uuid
from pathlib import Path

import httpx
from PIL import Image, ImageOps, ImageStat
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Photo

log = logging.getLogger(__name__)

THEMES = ("romantic", "sad", "god", "love", "cartoon")

# English search terms (the providers index in English). Scenery / objects first: far fewer problems than people.
QUERIES: dict[str, list[tuple[str, str]]] = {  # theme -> [(provider-kind, query)]
    "romantic": [("photo", "red roses closeup"), ("photo", "rose petals bokeh"), ("photo", "candle light flowers"),
                 ("photo", "pink sunset sky"), ("photo", "lavender field sunset"), ("photo", "heart lights bokeh")],
    "sad": [("photo", "rain window drops"), ("photo", "foggy lonely road"), ("photo", "moody ocean dark"),
            ("photo", "empty bench autumn"), ("photo", "rainy night city lights"), ("photo", "tree silhouette cloudy sky")],
    "god": [("photo", "diya oil lamp"), ("photo", "lotus flower pond"), ("photo", "marigold flowers"),
            ("photo", "temple sunrise india"), ("photo", "incense smoke"), ("photo", "ganesha idol"),
            ("photo", "krishna idol"), ("photo", "temple bells"), ("photo", "ganga aarti")],
    "love": [("photo", "golden hour sunset"), ("photo", "flower bouquet"), ("photo", "starry night sky"),
             ("photo", "hot air balloons sky"), ("photo", "cherry blossom"), ("photo", "heart shaped clouds")],
    "cartoon": [("illustration", "cartoon landscape"), ("illustration", "fairy tale castle"), ("illustration", "cartoon forest"),
                ("illustration", "village illustration"), ("illustration", "cute animals cartoon")],
}

_WORD = re.compile(r"[a-z]+")
# Known characters / brands / logos: never use (copyright + trademark). Matched against alt text / tags / our own query.
BLOCK_IP = {
    "disney", "mickey", "minnie", "pixar", "marvel", "dc", "batman", "superman", "spiderman", "avengers", "pokemon", "pikachu",
    "mario", "nintendo", "naruto", "anime", "manga", "frozen", "elsa", "peppa", "minion", "minions", "simpsons", "doraemon",
    "shinchan", "bheem", "barbie", "kitty", "snoopy", "garfield", "tom", "jerry", "logo", "logos", "brand", "trademark",
    "nike", "adidas", "starbucks", "cocacola", "coca", "apple", "google", "facebook", "instagram", "youtube", "whatsapp",
    "sticker", "meme", "watermark", "copyright",
}
BLOCK_PEOPLE = {
    "man", "men", "woman", "women", "girl", "girls", "boy", "boys", "people", "person", "couple", "child", "children", "kid",
    "kids", "baby", "portrait", "model", "face", "lady", "bride", "groom", "family", "friends", "crowd", "selfie", "hand", "hands",
    "male", "female", "human", "mother", "father", "wedding", "dancer", "yoga",
}
BLOCK_UNSAFE = {
    "nude", "naked", "sexy", "bikini", "lingerie", "erotic", "gun", "weapon", "knife", "blood", "skull", "war", "cigarette",
    "smoking", "alcohol", "beer", "wine", "whisky", "drug", "drugs", "corpse", "grave", "coffin", "funeral", "suicide",
}


class PhotoError(Exception):
    pass


def photo_dir() -> Path:
    return Path(get_settings().media_dir) / "photos"


def photo_path(p: Photo) -> Path:
    return photo_dir() / p.file_name


def configured_providers() -> list[str]:
    s = get_settings()
    return [n for n, k in (("pexels", s.pexels_api_key), ("pixabay", s.pixabay_api_key)) if k]


def _client() -> httpx.AsyncClient:  # tests replace this to inject a mock transport
    return httpx.AsyncClient(timeout=20, follow_redirects=True)


# ---------- candidate filtering ------------------------------------------------------------------------------------

def blocked_reason(text: str, *, allow_people: bool | None = None) -> str | None:
    """Why this alt text / tags must not be used (None = fine). Best effort: provider text is not exhaustive."""
    words = set(_WORD.findall(text.lower()))
    joined = text.lower().replace(" ", "")
    if allow_people is None:
        allow_people = get_settings().photo_allow_people
    for w in BLOCK_IP:
        if w in words or (len(w) > 4 and w in joined):
            return f"ip:{w}"
    if words & BLOCK_UNSAFE:
        return "unsafe:" + sorted(words & BLOCK_UNSAFE)[0]
    if not allow_people and words & BLOCK_PEOPLE:
        return "people:" + sorted(words & BLOCK_PEOPLE)[0]
    return None


def _creator(name: str) -> str:
    return re.sub(r"[\x00-\x1f<>]", "", name or "").strip()[:120]


def credit_for(p: Photo) -> tuple[str, str]:
    """(text to show/burn in, link). Only plain ASCII names are burned into the video (the font would show boxes otherwise)."""
    site = "Pexels" if p.provider == "pexels" else "Pixabay"
    who = p.creator_name if re.fullmatch(r"[A-Za-z0-9 ._-]{1,40}", p.creator_name or "") else ""
    label = "Photo" if p.kind == "photo" else "Image"
    return (f"{label}: {who} / {site}" if who else f"{label}: {site}"), p.source_url


def _luma_ok(img: Image.Image) -> bool:
    mean = ImageStat.Stat(img.convert("L").resize((64, 64))).mean[0]
    return 14 <= mean <= 240


def process_download(raw: bytes, *, min_w: int, min_h: int) -> tuple[bytes, int, int]:
    """Decode, validate and normalise a downloaded image -> (jpeg bytes, width, height). Raises PhotoError."""
    Image.MAX_IMAGE_PIXELS = 120_000_000
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception as e:  # noqa: BLE001  (corrupt, truncated, decompression bomb ...)
        raise PhotoError(f"unreadable image: {e}") from e
    img = ImageOps.exif_transpose(img).convert("RGB")
    w, h = img.size
    if w < min_w or h < min_h:
        raise PhotoError(f"too small {w}x{h}")
    if not 1.3 <= h / w <= 2.2:
        raise PhotoError(f"bad aspect {w}x{h}")
    if not _luma_ok(img):
        raise PhotoError("too dark/bright")
    longest = 2800
    if max(w, h) > longest:
        k = longest / max(w, h)
        img = img.resize((round(w * k), round(h * k)), Image.LANCZOS)
        w, h = img.size
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90, optimize=True, progressive=True)
    return buf.getvalue(), w, h


# ---------- providers ----------------------------------------------------------------------------------------------

_cache: dict[tuple, tuple[float, list[dict]]] = {}  # Pixabay asks that requests be cached for 24h
CACHE_TTL = 24 * 3600


async def _search_pexels(c: httpx.AsyncClient, query: str, page: int) -> list[dict]:
    s = get_settings()
    r = await c.get("https://api.pexels.com/v1/search", headers={"Authorization": s.pexels_api_key},
                    params={"query": query, "orientation": "portrait", "per_page": 40, "page": page})
    if r.status_code == 429:
        raise PhotoError("pexels rate limit")
    r.raise_for_status()
    out = []
    for p in r.json().get("photos", []):
        src = p.get("src", {})
        out.append({
            "provider": "pexels", "id": str(p["id"]), "kind": "photo", "w": p.get("width", 0), "h": p.get("height", 0),
            "url": src.get("original"), "page": p.get("url", ""), "creator": _creator(p.get("photographer", "")),
            "creator_url": p.get("photographer_url", ""), "text": p.get("alt", ""), "full_res": True,
        })
    return out


async def _search_pixabay(c: httpx.AsyncClient, query: str, kind: str, page: int) -> list[dict]:
    s = get_settings()
    r = await c.get("https://pixabay.com/api/", params={
        "key": s.pixabay_api_key, "q": query[:100], "image_type": kind, "orientation": "vertical", "safesearch": "true",
        "min_width": 720, "min_height": s.pixabay_min_height, "per_page": 40, "page": page,
    })
    if r.status_code == 429:
        raise PhotoError("pixabay rate limit")
    r.raise_for_status()
    out = []
    for p in r.json().get("hits", []):
        full = p.get("imageURL")  # only for accounts with full API access; otherwise largeImageURL (max 1280px)
        out.append({
            "provider": "pixabay", "id": str(p["id"]), "kind": kind, "w": p.get("imageWidth", 0), "h": p.get("imageHeight", 0),
            "url": full or p.get("largeImageURL"), "page": p.get("pageURL", ""), "creator": _creator(p.get("user", "")),
            "creator_url": f"https://pixabay.com/users/{p.get('user', '')}-{p.get('user_id', '')}/", "text": p.get("tags", ""),
            "full_res": bool(full),
        })
    return out


async def _candidates(c: httpx.AsyncClient, provider: str, kind: str, query: str, page: int) -> list[dict]:
    key = (provider, kind, query, page)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_TTL:
        return hit[1]
    res = await (_search_pexels(c, query, page) if provider == "pexels" else _search_pixabay(c, query, kind, page))
    _cache[key] = (time.monotonic(), res)
    return res


async def _download(c: httpx.AsyncClient, url: str, limit: int = 60_000_000) -> bytes:
    async with c.stream("GET", url) as r:
        r.raise_for_status()
        if int(r.headers.get("content-length") or 0) > limit:
            raise PhotoError("file too large")
        buf = bytearray()
        async for chunk in r.aiter_bytes():
            buf += chunk
            if len(buf) > limit:
                raise PhotoError("file too large")
        return bytes(buf)


def providers_for(theme: str) -> list[str]:
    have = configured_providers()
    if theme == "cartoon":  # illustrations exist only on Pixabay
        return [p for p in have if p == "pixabay"]
    return have  # Pexels first: original-resolution files


async def fetch_theme(session: AsyncSession, theme: str, limit: int | None = None) -> dict:
    """Download up to `limit` NEW photos for a theme into our library. Safe to call repeatedly."""
    if theme not in THEMES:
        raise ValueError("unknown theme")
    s = get_settings()
    limit = limit or s.photo_fetch_per_theme
    stats = {"theme": theme, "added": 0, "rejected": 0, "duplicates": 0, "errors": 0, "providers": providers_for(theme)}
    if not stats["providers"]:
        return {**stats, "note": "no API key configured for this theme"}
    photo_dir().mkdir(parents=True, exist_ok=True)
    day = int(time.time() // 86400)
    queries = QUERIES[theme][day % len(QUERIES[theme]):] + QUERIES[theme][: day % len(QUERIES[theme])]  # rotate daily

    async with _client() as c:
        for kind, query in queries:
            for provider in stats["providers"]:
                for page in (1, 2):
                    if stats["added"] >= limit:
                        return stats
                    try:
                        cands = await _candidates(c, provider, kind, query, page)
                    except (httpx.HTTPError, PhotoError, ValueError, KeyError) as e:
                        log.warning("photo search failed %s %r: %s", provider, query, e)
                        stats["errors"] += 1
                        break
                    for cand in cands:
                        if stats["added"] >= limit:
                            return stats
                        if not cand.get("url"):
                            continue
                        exists = (await session.execute(
                            select(Photo.id).where(Photo.provider == provider, Photo.provider_id == cand["id"]))).first()
                        if exists:
                            stats["duplicates"] += 1
                            continue
                        if blocked_reason(cand["text"]):  # our own query words are not checked: "ganesha idol" is a wanted subject
                            stats["rejected"] += 1
                            continue
                        if await _ingest(session, c, cand, theme=theme, query=query, kind=cand["kind"]) is None:
                            stats["rejected"] += 1
                            continue
                        stats["added"] += 1
    return stats


async def top_up(session: AsyncSession) -> list[dict]:
    """Daily job body: a few new photos for every theme."""
    out = []
    for t in THEMES:
        try:
            out.append(await fetch_theme(session, t))
        except Exception:  # noqa: BLE001  one theme failing must not stop the others
            log.exception("photo top-up failed theme=%s", t)
            await session.rollback()
            out.append({"theme": t, "error": True})
    return out


async def pick_photo(session: AsyncSession, theme: str, seed: str) -> Photo | None:
    """Least-used active photo of the theme (deterministic tie-break by seed) whose file still exists. Does not count the use:
    the caller does `photo.used_count += 1` once the video row is really created."""
    rows = list((await session.execute(
        select(Photo).where(Photo.theme == theme, Photo.status == "active").order_by(Photo.used_count, Photo.created_at).limit(24)
    )).scalars())
    rows = [p for p in rows if photo_path(p).is_file()]
    if not rows:
        return None
    lowest = rows[0].used_count
    pool = [p for p in rows if p.used_count == lowest]
    return pool[int(hashlib.md5(seed.encode()).hexdigest()[:8], 16) % len(pool)]


async def has_photos(session: AsyncSession, theme: str) -> bool:
    return (await session.execute(select(Photo.id).where(Photo.theme == theme, Photo.status == "active").limit(1))).first() is not None


async def library_stats(session: AsyncSession) -> dict:
    rows = (await session.execute(
        select(Photo.theme, Photo.status, func.count()).group_by(Photo.theme, Photo.status))).all()
    stats: dict = {t: {"active": 0, "rejected": 0} for t in THEMES}
    for theme, status, n in rows:
        stats.setdefault(theme, {"active": 0, "rejected": 0})[status] = n
    return {"themes": stats, "providers": configured_providers()}


async def _ingest(session: AsyncSession, c: httpx.AsyncClient, cand: dict, *, theme: str, query: str, kind: str) -> Photo | None:
    """Download + validate + store one candidate. None if it fails the quality/safety gate."""
    s = get_settings()
    min_h = s.photo_min_height if cand["full_res"] else s.pixabay_min_height
    min_w = s.photo_min_width if cand["full_res"] else 720
    try:
        data, w, h = process_download(await _download(c, cand["url"]), min_w=min_w, min_h=min_h)
    except (PhotoError, httpx.HTTPError) as e:
        log.info("photo rejected %s/%s: %s", cand["provider"], cand["id"], e)
        return None
    photo_dir().mkdir(parents=True, exist_ok=True)
    name = f"{cand['provider']}_{cand['id']}.jpg"
    tmp = photo_dir() / f".{name}.{uuid.uuid4().hex[:6]}.part"
    tmp.write_bytes(data)
    tmp.replace(photo_dir() / name)
    p = Photo(provider=cand["provider"], provider_id=cand["id"], theme=theme, query=query, kind=kind, width=w, height=h, file_name=name,
              source_url=cand["page"][:500], creator_name=cand["creator"], creator_url=cand["creator_url"][:500], description=cand["text"][:300])
    session.add(p)
    try:
        await session.commit()
    except IntegrityError:  # a parallel request stored the same stock photo first (same bytes, same file name): use that row
        await session.rollback()
        return (await session.execute(select(Photo).where(Photo.provider == cand["provider"], Photo.provider_id == cand["id"]))).scalars().first()
    return p


async def find_for_query(session: AsyncSession, queries: list[str], *, theme: str = "news", max_tries: int = 6, variant: int = 0) -> Photo | None:
    """A good stock photo for these English search terms (a news story's subject). Reuses photos already in the library.
    `variant` rotates the result list so different stories with similar keywords get different photos (deterministic per story).
    Never raises: no key / outage / nothing suitable -> None and the caller uses a plain background."""
    providers = providers_for("romantic")  # every configured provider, Pexels first
    if not providers:
        return None
    tries = 0
    try:
        async with _client() as c:
            for q in queries:
                q = re.sub(r"[^A-Za-z0-9 ]", " ", q).strip()[:60]
                if not q:
                    continue
                for provider in providers:
                    try:
                        cands = await _candidates(c, provider, "photo", q, 1)
                    except (httpx.HTTPError, PhotoError, ValueError, KeyError) as e:
                        log.warning("news photo search failed %s %r: %s", provider, q, e)
                        continue
                    k = variant % len(cands) if cands else 0
                    for cand in cands[k:] + cands[:k]:
                        if not cand.get("url") or blocked_reason(cand["text"]):
                            continue
                        have = (await session.execute(select(Photo).where(Photo.provider == provider, Photo.provider_id == cand["id"]))).scalars().first()
                        if have is not None:
                            if have.status == "active" and photo_path(have).is_file():
                                return have
                            continue
                        tries += 1
                        got = await _ingest(session, c, cand, theme=theme, query=q, kind="photo")
                        if got is not None:
                            return got
                        if tries >= max_tries:
                            return None
    except Exception:  # noqa: BLE001  a news card must still come out without a photo
        log.exception("find_for_query failed")
        await session.rollback()
    return None
