import hashlib
import re
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Content

_PUNCT = re.compile(r"[\s​‌‍\.,;:!?\-–—'\"“”‘’()\[\]।॥✦0-9]+")


def body_hash(body: str) -> str:
    return hashlib.sha256(_PUNCT.sub("", body.lower()).encode("utf-8")).hexdigest()


async def save_content(
    session: AsyncSession,
    *,
    type_: str,
    mood: str,
    body: str,
    title: str | None,
    source: str,
    status: str,
    model: str | None,
    owner: uuid.UUID | None = None,
    daily_date: date | None = None,
    meta: dict | None = None,
) -> Content | None:
    """Insert content. Returns None if an identical body already exists (dedupe)."""
    h = body_hash(body)
    exists = (await session.execute(select(Content.id).where(Content.body_hash == h))).first()
    if exists:
        return None
    c = Content(
        type=type_, mood=mood, body=body, title=title, source=source, status=status,
        model=model, owner_device_id=owner, daily_date=daily_date, body_hash=h, meta=meta,
    )
    session.add(c)
    await session.flush()
    return c
