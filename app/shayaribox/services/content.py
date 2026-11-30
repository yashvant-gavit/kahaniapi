import math
import uuid

from sqlalchemy import asc, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shayaribox.models import SbCategory, SbItem
from app.shayaribox.schemas import CategoryIn, CategoryOut, ItemIn, ItemOut, ItemPageOut, ItemPatch


class NotFound(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Conflict(NotFound):
    pass


def item_out(i: SbItem) -> ItemOut:
    return ItemOut(
        id=i.id, category_id=i.category_id, type=i.type, text=i.text, author=i.author, answer=i.answer,
        is_adult=i.is_adult, likes=i.likes,
    )


def category_out(c: SbCategory, item_count: int) -> CategoryOut:
    return CategoryOut(
        id=c.id, title=c.title, hindi_title=c.hindi_title, type=c.type, emoji=c.emoji, gradient=list(c.gradient),
        is_adult=c.is_adult, is_devotional=c.is_devotional, item_count=item_count,
    )


def _published():
    return SbItem.status == "published"


async def _counts(session: AsyncSession) -> dict[str, int]:
    q = select(SbItem.category_id, func.count()).where(_published()).group_by(SbItem.category_id)
    return {cid: n for cid, n in (await session.execute(q)).all()}


async def list_categories(session: AsyncSession, *, type_: str | None, include_adult: bool) -> list[CategoryOut]:
    q = select(SbCategory).where(SbCategory.is_active.is_(True))
    if type_:
        q = q.where(SbCategory.type == type_)
    if not include_adult:
        q = q.where(SbCategory.is_adult.is_(False))
    rows = (await session.execute(q.order_by(SbCategory.sort_order, SbCategory.id))).scalars().all()
    counts = await _counts(session)
    return [category_out(c, counts.get(c.id, 0)) for c in rows]


async def active_category(session: AsyncSession, category_id: str) -> SbCategory:
    c = await session.get(SbCategory, category_id)
    if c is None or not c.is_active:
        raise NotFound("category_not_found", f"Category '{category_id}' not found")
    return c


_SORTS = {
    "latest": (desc(SbItem.created_at), desc(SbItem.pk)),
    "oldest": (asc(SbItem.created_at), asc(SbItem.pk)),
    "popular": (desc(SbItem.likes), asc(SbItem.pk)),
}


async def category_items(session: AsyncSession, category_id: str, *, page: int, page_size: int, sort: str) -> ItemPageOut:
    await active_category(session, category_id)
    where = (SbItem.category_id == category_id, _published())
    total = (await session.execute(select(func.count()).select_from(SbItem).where(*where))).scalar_one()
    rows = (
        await session.execute(
            select(SbItem).where(*where).order_by(*_SORTS[sort]).offset((page - 1) * page_size).limit(page_size)
        )
    ).scalars().all()
    total_pages = math.ceil(total / page_size) if total else 0
    has_more = page < total_pages
    return ItemPageOut(
        data=[item_out(i) for i in rows], page=page, page_size=page_size, total=total, total_pages=total_pages,
        has_more=has_more, next_page=page + 1 if has_more else None,
    )


async def featured_items(session: AsyncSession, *, limit: int, include_adult: bool) -> list[ItemOut]:
    q = (
        select(SbItem)
        .join(SbCategory, SbCategory.id == SbItem.category_id)
        .where(SbItem.is_featured.is_(True), _published(), SbCategory.is_active.is_(True))
    )
    if not include_adult:
        q = q.where(SbItem.is_adult.is_(False))
    q = q.order_by(SbItem.featured_rank, desc(SbItem.created_at), desc(SbItem.pk)).limit(limit)
    return [item_out(i) for i in (await session.execute(q)).scalars()]


# ---- admin ----

async def upsert_category(session: AsyncSession, category_id: str, body: CategoryIn) -> CategoryOut:
    c = await session.get(SbCategory, category_id)
    if c is None:
        c = SbCategory(id=category_id)
        session.add(c)
    c.title, c.hindi_title, c.type, c.emoji = body.title, body.hindi_title, body.type, body.emoji
    c.gradient, c.is_adult, c.is_devotional = body.gradient, body.is_adult, body.is_devotional
    c.sort_order, c.is_active = body.sort_order, body.is_active
    await session.commit()
    return category_out(c, (await _counts(session)).get(c.id, 0))


async def create_items(session: AsyncSession, items: list[ItemIn]) -> list[str]:
    """All or nothing: an unknown category or a duplicate id rejects the whole batch."""
    cats: dict[str, SbCategory] = {}
    for cid in {i.category_id for i in items}:
        c = await session.get(SbCategory, cid)
        if c is None:
            raise NotFound("category_not_found", f"Category '{cid}' not found")
        cats[cid] = c
    ids = [i.id or f"{i.category_id}-{uuid.uuid4().hex[:10]}" for i in items]
    if len(set(ids)) != len(ids):
        raise Conflict("item_exists", "The same id appears twice in the request")
    taken = (await session.execute(select(SbItem.id).where(SbItem.id.in_(ids)))).scalars().all()
    if taken:
        raise Conflict("item_exists", f"Item id already exists: {', '.join(sorted(taken))}")
    for public_id, i in zip(ids, items):
        cat = cats[i.category_id]
        session.add(SbItem(
            id=public_id, category_id=cat.id, type=cat.type, text=i.text.strip(), author=i.author, answer=i.answer,
            is_adult=cat.is_adult if i.is_adult is None else i.is_adult, is_featured=i.is_featured,
            featured_rank=i.featured_rank, likes=i.likes,
        ))
    await session.commit()
    return ids


async def patch_item(session: AsyncSession, item_id: str, body: ItemPatch) -> ItemOut:
    i = (await session.execute(select(SbItem).where(SbItem.id == item_id))).scalar_one_or_none()
    if i is None:
        raise NotFound("item_not_found", f"Item '{item_id}' not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        if value is None and field not in ("author", "answer"):
            continue  # only author/answer may be cleared to null
        setattr(i, field, value)
    await session.commit()
    return item_out(i)
