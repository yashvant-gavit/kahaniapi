import uuid
from collections import defaultdict

from fastapi import APIRouter, Depends
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import visible_to
from app.core.db import get_session
from app.core.security import current_device
from app.models import Content, Device, Event, Like
from app.schemas import EventsIn, EventsOut
from app.services.ranking import compute_score

router = APIRouter(prefix="/v1", tags=["events"])

MAX_READ_MS = 120_000  # ignore absurd read times (app left open)


@router.post("/events", response_model=EventsOut)
async def post_events(
    body: EventsIn,
    device: Device = Depends(current_device),
    session: AsyncSession = Depends(get_session),
):
    """Batch tracking. App should queue events and send up to 100 at a time."""
    ids = {e.content_id for e in body.events}
    allowed = set(
        (await session.execute(select(Content.id).where(Content.id.in_(ids), visible_to(device)))).scalars()
    )
    my_likes = set(
        (await session.execute(select(Like.content_id).where(Like.device_id == device.id, Like.content_id.in_(ids)))).scalars()
    )

    delta: dict[uuid.UUID, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    accepted = 0
    for e in body.events:
        if e.content_id not in allowed:
            continue
        accepted += 1
        session.add(Event(device_id=device.id, content_id=e.content_id, type=e.type, value=e.value))
        d = delta[e.content_id]
        if e.type == "view":
            d["views"] += 1
        elif e.type == "share":
            d["shares"] += 1
        elif e.type == "copy":
            d["copies"] += 1
        elif e.type == "read":
            d["read_ms_total"] += min(e.value, MAX_READ_MS)
        elif e.type == "like" and e.content_id not in my_likes:
            session.add(Like(device_id=device.id, content_id=e.content_id))
            my_likes.add(e.content_id)
            d["likes"] += 1
        elif e.type == "unlike" and e.content_id in my_likes:
            await session.execute(delete(Like).where(Like.device_id == device.id, Like.content_id == e.content_id))
            my_likes.discard(e.content_id)
            d["likes"] -= 1
    await session.flush()

    for cid, d in delta.items():
        vals = {k: getattr(Content, k) + v for k, v in d.items() if v}
        if vals:
            await session.execute(update(Content).where(Content.id == cid).values(**vals))
    await session.flush()

    if delta:
        rows = (await session.execute(select(Content).where(Content.id.in_(list(delta))))).scalars()
        for c in rows:
            await session.refresh(c)
            c.score = compute_score(c)
    await session.commit()
    return EventsOut(accepted=accepted)
