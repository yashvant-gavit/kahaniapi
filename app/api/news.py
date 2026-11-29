from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.core.security import current_device
from app.models import Device, NewsCard
from app.services import news as news_svc

router = APIRouter(prefix="/v1/news", tags=["news"])

_ERRORS = {  # NewsError.code -> (HTTP status, message)
    "unavailable": (503, "न्यूज़ सुविधा अभी उपलब्ध नहीं है।"),
    "provider_auth": (502, "न्यूज़ सेवा से जुड़ने में दिक्कत है।"),
    "provider_quota": (503, "अभी न्यूज़ लोड नहीं हो पा रही, थोड़ी देर बाद कोशिश करें।"),
    "provider_error": (502, "न्यूज़ सेवा अभी जवाब नहीं दे रही।"),
}


class NewsCardOut(BaseModel):
    id: str
    category: str
    format: str
    headline: str  # our short rewrite (shown on the image)
    summary: str
    image_url: str  # direct .jpg link: download/share it from the app
    source_name: str
    source_url: str  # the original article: show a "read more" link with it
    published_at: datetime | None = None
    credit: str | None = None  # photo credit, e.g. "Photo: Jane Doe / Pexels" (already drawn on the image)
    credit_url: str | None = None


def _out(c: NewsCard) -> NewsCardOut:
    return NewsCardOut(
        id=str(c.id), category=c.category, format=c.fmt, headline=c.headline, summary=c.summary, image_url=news_svc.image_url(c),
        source_name=c.source_name, source_url=c.source_url, published_at=c.published_at, credit=c.credit, credit_url=c.credit_url,
    )


def _check(category: str, fmt: str) -> None:
    if category not in news_svc.CATEGORIES:
        raise HTTPException(422, f"category must be one of {list(news_svc.CATEGORIES)}")
    if fmt not in news_svc.FORMATS:
        raise HTTPException(422, f"format must be one of {list(news_svc.FORMATS)}")


async def _cards(category: str, fmt: str, limit: int) -> list[NewsCard]:
    try:
        return await news_svc.trending_cards(category, fmt, limit)
    except news_svc.NewsError as e:
        status, message = _ERRORS.get(e.code, (502, "news error"))
        raise HTTPException(status, {"code": f"news_{e.code}", "message": message}) from e


@router.get("/categories")
async def categories(_: Device = Depends(current_device)):
    from app.services.news_card import CATEGORY_LABEL

    return {"categories": [{"id": k, "label": v} for k, v in CATEGORY_LABEL.items()], "formats": list(news_svc.FORMATS)}


@router.get("/trending", response_model=list[NewsCardOut])
async def trending(
    category: str = "general", format: str = "portrait", limit: int = Query(default=3, ge=1, le=5), _: Device = Depends(current_device),
):
    """Today's top stories as ready-made image cards (short headline over a licensed photo). Cached; first call can take a few seconds."""
    _check(category, format)
    return [_out(c) for c in await _cards(category, format, limit)]


@router.get("/top")
async def top(category: str = "general", format: str = "portrait", response: str = Query(default="json", pattern="^(json|image)$"),
              _: Device = Depends(current_device)):
    """The single top story. `response=image` returns the .jpg file itself, `json` returns the same fields as /trending."""
    _check(category, format)
    cards = await _cards(category, format, 1)
    if not cards:
        raise HTTPException(404, {"code": "no_news", "message": "अभी कोई उपयुक्त ख़बर नहीं मिली।"})
    if response == "image":
        return FileResponse(news_svc.news_root() / cards[0].file_name, media_type="image/jpeg")
    return _out(cards[0])
