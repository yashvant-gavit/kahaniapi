from fastapi import APIRouter

from app.shayaribox.api import accounts, admin, coins, content, games

router = APIRouter()
for r in (content.router, games.router, accounts.router, coins.router, coins.public_router, admin.router):
    router.include_router(r)
