from fastapi import APIRouter

from app.shayaribox.api import admin, content, games

router = APIRouter()
for r in (content.router, games.router, admin.router):
    router.include_router(r)
