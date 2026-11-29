"""Series lifecycle: create (bible) -> release one episode per cadence -> completed."""
import logging
import random
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MOODS, get_settings
from app.models import Content, Series
from app.services import moderation
from app.services.contents import save_content
from app.services.llm import LLM, EpisodeContext

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
MIN_EPISODE_CHARS = 200
LAST_ENDING_CHARS = 700

THEMES = {
    "romantic": ["बारिश में हुई पहली मुलाक़ात", "पुराने ख़त जो देर से पहुँचे", "दो अलग शहरों की चिट्ठी वाली दोस्ती", "शादी के मंडप से पहले की एक रात"],
    "love": ["माँ और बेटी के बीच की अनकही बात", "दादी की संदूक में छुपा राज़", "दो बिछड़े भाइयों का मिलन", "पुराने मोहल्ले की वापसी"],
    "god": ["एक ग़रीब भक्त की सच्ची श्रद्धा", "मंदिर की घंटी की लोक-कथा", "गाँव के मेले में हुआ छोटा चमत्कार", "सच्ची सेवा का फल"],
    "sad": ["बिछड़ने के बाद नई शुरुआत", "पिता की आख़िरी चिट्ठी में छुपी सीख", "टूटे सपनों से फिर उठने की कहानी", "परदेस गए बेटे का इंतज़ार"],
}


def _bible_text(b) -> str:
    return " ".join([b.title, b.synopsis, b.setting, *[str(c) for c in b.characters], *b.outline])


async def create_series(
    session: AsyncSession, llm: LLM, mood: str, theme: str | None = None,
    total: int | None = None, first_date: date | None = None,
) -> Series:
    s = get_settings()
    total = total or s.series_episodes_default
    last_err: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            bible = await llm.series_bible(mood, theme or random.choice(THEMES[mood]), total)
        except Exception as e:  # noqa: BLE001
            last_err = e
            log.exception("bible generation failed")
            continue
        if not moderation.check_output(_bible_text(bible), mood, allow_violence=True).allowed:
            last_err = ValueError("bible rejected by moderation")
            continue
        series = Series(
            title=bible.title, synopsis=bible.synopsis, mood=mood, status="active", total_episodes=total,
            cadence_days=s.series_cadence_days, next_episode_date=first_date, bible=bible.to_json(), model=bible.model,
        )
        session.add(series)
        await session.flush()
        return series
    raise RuntimeError(f"could not create series: {last_err}")


async def generate_next_episode(session: AsyncSession, llm: LLM, series: Series, release_date: date) -> Content | None:
    """Generate episode N+1 using the bible + summaries of all earlier episodes."""
    if series.generated_count >= series.total_episodes:
        return None
    number = series.generated_count + 1
    prev = list(
        (await session.execute(
            select(Content).where(Content.series_id == series.id).order_by(Content.episode_no)
        )).scalars()
    )
    ctx = EpisodeContext(
        title=series.title, synopsis=series.synopsis, mood=series.mood, bible=series.bible,
        number=number, total=series.total_episodes,
        previous_summaries=[(c.meta or {}).get("summary", "") for c in prev],
        last_ending=prev[-1].body[-LAST_ENDING_CHARS:] if prev else None,
    )
    status = "published" if get_settings().auto_publish else "draft"

    for _ in range(MAX_ATTEMPTS):
        try:
            ep = await llm.episode(ctx)
        except Exception:  # noqa: BLE001
            log.exception("episode generation failed series=%s n=%s", series.id, number)
            continue
        if len(ep.body) < MIN_EPISODE_CHARS:
            continue
        if not moderation.check_output(f"{ep.title} {ep.body} {ep.summary}", series.mood, allow_violence=True).allowed:
            continue
        c = await save_content(
            session, type_="kahani", mood=series.mood, body=ep.body, title=ep.title, source="ai_series",
            status=status, model=ep.model, daily_date=release_date, meta={"summary": ep.summary},
        )
        if c is None:
            continue
        c.series_id, c.episode_no = series.id, number
        series.generated_count = number
        series.next_episode_date = release_date + timedelta(days=series.cadence_days)
        if number >= series.total_episodes:
            series.status = "completed"
        await session.flush()
        return c
    log.warning("episode %s of series %s failed after retries; will retry next run", number, series.id)
    return None


async def ensure_active_series(session: AsyncSession, llm: LLM, first_date: date) -> int:
    """Keep `active_series_target` series running. New ones go to the least-covered mood."""
    target = get_settings().active_series_target
    rows = (await session.execute(select(Series.mood, func.count()).where(Series.status == "active").group_by(Series.mood))).all()
    counts = {m: 0 for m in MOODS}
    counts.update({m: n for m, n in rows})
    created = 0
    while sum(counts.values()) < target:
        mood = min(MOODS, key=lambda m: (counts[m], random.random()))
        try:
            await create_series(session, llm, mood, first_date=first_date)
        except RuntimeError:
            break
        counts[mood] += 1
        created += 1
    return created


async def release_due(session: AsyncSession, llm: LLM, release_date: date) -> dict:
    """Generate the next episode for every active series that is due on `release_date`."""
    due = list(
        (await session.execute(
            select(Series).where(
                Series.status == "active", Series.generated_count < Series.total_episodes,
                (Series.next_episode_date.is_(None)) | (Series.next_episode_date <= release_date),
            )
        )).scalars()
    )
    done = failed = 0
    for s in due:
        if await generate_next_episode(session, llm, s, release_date):
            done += 1
        else:
            failed += 1
        await session.commit()
    return {"due": len(due), "released": done, "failed": failed}


async def nightly(session: AsyncSession, llm: LLM, release_date: date) -> dict:
    created = await ensure_active_series(session, llm, release_date)
    await session.commit()
    res = await release_due(session, llm, release_date)
    return {"series_created": created, **res}
