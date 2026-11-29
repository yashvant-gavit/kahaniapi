"""Word timings -> short caption chunks -> transparent PNG layers (Pillow + Raqm, so Hindi conjuncts and matras shape correctly)."""
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.services.cartoon.tts import Word, spread_words
from app.services.video import FONTS, _wrap

_END = re.compile(r"[।.?!]$")
_SOFT = re.compile(r"[,;:]$")


@dataclass
class Chunk:
    text: str
    start: float
    end: float


def chunk_words(words: list[Word], *, max_chars: int = 28, max_words: int = 6, gap: float = 0.6, total: float | None = None) -> list[Chunk]:
    """Readable 1-2 line captions: break at sentence ends, on a pause, or when a line gets long. Each chunk stays on screen until the next
    one starts (no flicker), the last one until `total` (or a moment after its last word)."""
    groups: list[list[Word]] = []
    cur: list[Word] = []
    for w in words:
        text = " ".join(x.text for x in cur + [w])
        if cur and (len(text) > max_chars or len(cur) >= max_words or w.start - cur[-1].end > gap):
            groups.append(cur)
            cur = []
        cur.append(w)
        if _END.search(w.text) or (_SOFT.search(w.text) and len(" ".join(x.text for x in cur)) > max_chars // 2):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    chunks = [Chunk(" ".join(w.text for w in g), g[0].start, g[-1].end) for g in groups]
    for i, c in enumerate(chunks):
        hold = c.end + 0.8  # a caption lingers a little after its last word, but not through a long pause
        nxt = chunks[i + 1].start if i + 1 < len(chunks) else None
        c.end = min(nxt, hold) if nxt is not None else (min(total, hold) if total else hold)
        c.end = max(c.end, c.start + 0.3)
    return chunks


def chunks_for(words: list[Word], text: str, audio_seconds: float) -> list[Chunk]:
    """Use the provider's word timings; if it gave none, spread the narration evenly over the audio."""
    return chunk_words(words or spread_words(text, 0.0, audio_seconds), total=audio_seconds)


def render_caption(text: str, w: int, h: int, out: Path) -> None:
    """One caption as a full-frame transparent PNG: white text, dark outline, lower third of the screen."""
    probe = ImageDraw.Draw(Image.new("L", (10, 10)))
    max_w = int(w * 0.84)
    for size in range(int(w * 0.075), int(w * 0.045), -2):
        font = ImageFont.truetype(str(FONTS["noto"]), size, layout_engine=ImageFont.Layout.RAQM)
        lines = _wrap(probe, text, font, max_w)
        if len(lines) <= 2:
            break
    lh = int(size * 1.4)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = int(h * 0.80) - len(lines) * lh // 2
    stroke = max(3, size // 9)
    for i, line in enumerate(lines):
        d.text((w // 2, y + i * lh), line, font=font, fill=(255, 255, 255, 255), anchor="ma", stroke_width=stroke, stroke_fill=(20, 12, 30, 255))
    img.save(out)
