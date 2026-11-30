import logging

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.core.config import get_settings

from app.api import admin, ads, config, devices, premium, events, favourites, feed, generate, series, video, news, cartoon, stylize
from app.shayaribox.api import router as shayaribox_router

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="Kahani Backend", version="0.1.0")

for r in (devices.router, feed.router, events.router, favourites.router, generate.router, series.router, video.router, news.router, cartoon.router, stylize.router, config.router, premium.router, ads.router, ads.admin_router, admin.router):
    app.include_router(r)

# ShayariBox app APIs live in app/shayaribox (own routes, schemas, services, sb_* tables)
app.include_router(shayaribox_router)


@app.get("/health", tags=["meta"])
async def health():
    return {"ok": True}


# Rendered videos are served as plain files: /media/videos/<id>.mp4  (in production let nginx serve this folder directly)
_videos_dir = Path(get_settings().media_dir) / "videos"
_videos_dir.mkdir(parents=True, exist_ok=True)
_news_dir = Path(get_settings().media_dir) / "news"
_news_dir.mkdir(parents=True, exist_ok=True)
_cartoons_dir = Path(get_settings().media_dir) / "cartoons"
_cartoons_dir.mkdir(parents=True, exist_ok=True)
app.mount("/media/cartoons", StaticFiles(directory=_cartoons_dir), name="media_cartoons")
app.mount("/media/news", StaticFiles(directory=_news_dir), name="media_news")
app.mount("/media/videos", StaticFiles(directory=_videos_dir), name="media")  # photos next to it are NOT served
