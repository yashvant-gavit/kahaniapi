"""Daily content generation (used by the worker and the admin trigger)."""
import logging
import random
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MOODS, get_settings
from app.services import moderation
from app.services.contents import save_content
from app.services.llm import LLM

log = logging.getLogger(__name__)

TOPICS = {
    "romantic": ["पहली मुलाक़ात", "इंतज़ार", "बारिश की शाम", "चाँदनी रात", "पुराना ख़त", "आँखों की बात", "हाथों में हाथ"],
    "sad": ["बिछड़ने के बाद", "तन्हाई", "यादें", "अधूरी बात", "टूटा भरोसा", "देर रात की ख़ामोशी", "उम्मीद की किरण"],
    "god": ["सुबह की प्रार्थना", "भरोसा", "शुक्रगुज़ारी", "माँ का आशीर्वाद", "मुश्किल में हिम्मत", "मन की शांति"],
    "love": ["साथ निभाना", "बिना कहे समझना", "घर जैसा अपनापन", "छोटी-छोटी ख़ुशियाँ", "सच्चा साथी", "दूरी में भी पास"],
}


async def generate_daily(session: AsyncSession, llm: LLM, for_date: date, per_mood: int | None = None) -> dict:
    s = get_settings()
    per_mood = per_mood or s.daily_items_per_mood
    status = "published" if s.auto_publish else "draft"
    created = rejected = 0

    for mood in MOODS:
        topics = random.sample(TOPICS[mood], k=min(per_mood, len(TOPICS[mood])))
        for i in range(per_mood):
            is_quote = i % 3 == 2
            ok = False
            for _ in range(3):  # retry on moderation fail or duplicate
                try:
                    if is_quote:
                        gen = await llm.quote(mood, topics[i % len(topics)])
                    else:
                        gen = await llm.shayari(mood, topics[i % len(topics)], None)
                except Exception:
                    log.exception("daily generation LLM error")
                    continue
                if not moderation.check_output(gen.body, mood).allowed:
                    rejected += 1
                    continue
                c = await save_content(
                    session, type_="quote" if is_quote else "shayari", mood=mood, body=gen.body,
                    title=gen.title, source="ai_daily", status=status, model=gen.model, daily_date=for_date,
                    meta={"topic": topics[i % len(topics)]},
                )
                if c is not None:
                    created += 1
                    ok = True
                    break
            if not ok:
                log.warning("daily slot failed mood=%s i=%s", mood, i)
    await session.commit()
    return {"date": for_date.isoformat(), "created": created, "rejected_by_moderation": rejected}
