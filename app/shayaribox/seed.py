"""Load the ShayariBox starter content. Idempotent: rows that already exist are left alone.

    python -m app.shayaribox.seed            # uses DATABASE_URL from .env
"""
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_sessionmaker
from app.shayaribox.data import seed_data as d
from app.shayaribox.models import SbCategory, SbItem
from app.shayaribox.services.games import add_prompts


async def seed(session: AsyncSession) -> dict[str, int]:
    added = {"categories": 0, "items": 0, "prompts": 0}
    have_cats = set((await session.execute(select(SbCategory.id))).scalars())
    have_items = set((await session.execute(select(SbItem.id))).scalars())
    for order, (cid, title, hindi, type_, emoji, gradient, adult, devotional) in enumerate(d.CATEGORIES):
        if cid not in have_cats:
            session.add(SbCategory(
                id=cid, title=title, hindi_title=hindi, type=type_, emoji=emoji, gradient=gradient,
                is_adult=adult, is_devotional=devotional, sort_order=(order + 1) * 10,
            ))
            added["categories"] += 1
    await session.flush()
    for rank, (cid, title, hindi, type_, emoji, gradient, adult, devotional) in enumerate(d.CATEGORIES):
        first_id = d.FIRST_ITEM_ID[cid]
        stem = first_id[:-2]  # "love-1" -> "love"
        # Insert the last item first so the app's own seed item is the newest (shown first with sort=latest).
        for n, entry in reversed(list(enumerate(d.ITEMS[cid]))):
            item_id = first_id if n == 0 else f"{stem}-{n + 1}"
            if item_id in have_items:
                continue
            text, answer = entry if isinstance(entry, tuple) else (entry, None)
            likes = d.FIRST_ITEM_LIKES[cid] if n == 0 else max(50, d.FIRST_ITEM_LIKES[cid] // (n + 1))
            session.add(SbItem(
                id=item_id, category_id=cid, type=type_, text=text, answer=answer, is_adult=adult,
                is_featured=n in d.FEATURED_INDEXES, featured_rank=rank + 1, likes=likes,
            ))
            await session.flush()  # one by one so created_at / pk follow the insert order
            added["items"] += 1
    await session.commit()
    added["prompts"] = await add_prompts(session, d.TRUTHS, d.DARES)
    return added


async def main() -> None:
    async with get_sessionmaker()() as session:
        print(await seed(session))


if __name__ == "__main__":
    asyncio.run(main())
