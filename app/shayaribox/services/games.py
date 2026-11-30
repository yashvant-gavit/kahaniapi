from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shayaribox.models import SbTruthDare


async def truth_dare(session: AsyncSession) -> dict[str, list[str]]:
    rows = (
        await session.execute(
            select(SbTruthDare.kind, SbTruthDare.text)
            .where(SbTruthDare.is_active.is_(True))
            .order_by(SbTruthDare.sort_order, SbTruthDare.pk)
        )
    ).all()
    return {
        "truths": [t for k, t in rows if k == "truth"],
        "dares": [t for k, t in rows if k == "dare"],
    }


async def add_prompts(session: AsyncSession, truths: list[str], dares: list[str]) -> int:
    """Adds new prompts at the end; texts that already exist (or repeat in the request) are skipped."""
    existing = set((await session.execute(select(SbTruthDare.kind, SbTruthDare.text))).all())
    next_order = ((await session.execute(select(func.max(SbTruthDare.sort_order)))).scalar() or 0) + 1
    added = 0
    for kind, texts in (("truth", truths), ("dare", dares)):
        for text in texts:
            if (kind, text) in existing:
                continue
            existing.add((kind, text))
            session.add(SbTruthDare(kind=kind, text=text, sort_order=next_order))
            next_order += 1
            added += 1
    await session.commit()
    return added
