import logging
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import to_out
from app.core.db import get_session
from app.core.security import current_device
from app.models import Content, Device, Generation
from app.schemas import GenerateOut, MyWordsIn, NameShayariIn, QuotaOut, StoryIn
from app.services import moderation, quota
from app.services.contents import save_content
from app.services.llm import Generated, get_llm

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/generate", tags=["generate"])

MAX_ATTEMPTS = 2
MIN_STORY_CHARS = 200


async def _run(
    session: AsyncSession, device: Device, *, kind: str, mood: str, raw_input: str,
    produce: Callable[[], Awaitable[Generated]], is_story: bool = False,
) -> GenerateOut:
    async def q() -> QuotaOut:
        return QuotaOut(**await quota.status(session, device))

    def log_gen(outcome: str, content: Content | None = None) -> None:
        session.add(Generation(
            device_id=device.id, kind=kind, input_text=raw_input, mood=mood,
            outcome=outcome, content_id=content.id if content else None,
        ))

    # 1) input moderation (self-harm gets a support message, not a poem/story)
    mod = moderation.check_input(raw_input)
    if not mod.allowed:
        log_gen("support" if mod.category == "self_harm" else "blocked_input")
        await session.commit()
        return GenerateOut(
            status="support" if mod.category == "self_harm" else "blocked",
            message=mod.message, quota=await q(),
        )

    # 2) quota
    if not await quota.can_generate(session, device, "story" if is_story else "shayari"):
        msg = "आज की फ्री कहानी पूरी हो गई। विज्ञापन देखकर और पाएँ।" if is_story else "आज की फ्री शायरी पूरी हो गई। विज्ञापन देखकर और पाएँ।"
        raise HTTPException(429, {"code": "quota_exceeded", "message": msg})

    # 3) generate + output moderation
    for _ in range(MAX_ATTEMPTS):
        try:
            gen = await produce()
        except Exception:  # noqa: BLE001
            log.exception("LLM call failed")
            continue
        if is_story and len(gen.body) < MIN_STORY_CHARS:
            continue
        # stories may mention conflict (e.g. a mythological battle); abuse/sexual/self-harm stay blocked
        if not moderation.check_output(f"{gen.title or ''} {gen.body}", mood, allow_violence=is_story).allowed:
            continue
        content = await save_content(
            session, type_="kahani" if is_story else "shayari", mood=mood, body=gen.body, title=gen.title,
            source="user_generated", status="private", model=gen.model, owner=device.id,
            meta={"kind": kind},
        )
        if content is None:  # identical text exists; try again for a fresh one
            continue
        log_gen("ok", content)
        await session.flush()
        await quota.consume(session, device, "story" if is_story else "shayari")
        await session.commit()
        out = (await to_out(session, device, [content]))[0]
        return GenerateOut(status="ok", content=out, quota=await q())

    log_gen("blocked_output")
    await session.commit()
    raise HTTPException(503, {"code": "generation_failed", "message": "अभी रचना नहीं बन पाई, कृपया दोबारा कोशिश करें।"})


@router.get("/quota", response_model=QuotaOut)
async def get_quota(device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    return QuotaOut(**await quota.status(session, device))


@router.post("/name-shayari", response_model=GenerateOut)
async def name_shayari(body: NameShayariIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    return await _run(
        session, device, kind="name_shayari", mood=body.mood, raw_input=body.name,
        produce=lambda: get_llm().shayari(body.mood, None, body.name),
    )


@router.post("/my-words", response_model=GenerateOut)
async def my_words(body: MyWordsIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    return await _run(
        session, device, kind="my_words", mood=body.mood, raw_input=body.text,
        produce=lambda: get_llm().shayari(body.mood, body.text, None),
    )


@router.post("/story", response_model=GenerateOut)
async def story(body: StoryIn, device: Device = Depends(current_device), session: AsyncSession = Depends(get_session)):
    """Kahani generator (Sonnet). One short story from the user's idea; private to the device."""
    return await _run(
        session, device, kind="story", mood=body.mood, raw_input=body.idea, is_story=True,
        produce=lambda: get_llm().story(body.idea, body.mood),
    )
