"""Render a news image card: stock photo (or a plain dark gradient) + short headline + one-line summary + source credit.

Pure Pillow, no network, no DB: `render_card()` is a blocking function (call it with asyncio.to_thread).
Readability rule: the photo stays visible at the top; a dark gradient grows from the middle to the bottom where the text
sits, and gets stronger automatically when the photo is bright.
"""
import re
import shutil
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

from app.services.video import FONTS, _rgb, _wrap

FORMATS: dict[str, tuple[int, int]] = {"portrait": (1080, 1350), "square": (1080, 1080), "story": (1080, 1920)}
CATEGORY_LABEL = {
    "general": "आज की ख़बर", "world": "दुनिया", "nation": "देश", "business": "कारोबार", "technology": "टेक",
    "entertainment": "मनोरंजन", "sports": "खेल", "science": "विज्ञान", "health": "सेहत",
}
ACCENT = "#e63946"
_SAFE = re.compile(r"[^ऀ-ॿ A-Za-z0-9.,&'()\-:/|]")  # what the bundled fonts can actually draw


def safe_text(text: str, limit: int = 40) -> str:
    return _SAFE.sub("", text or "").strip()[:limit].strip()


def _font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS[kind]), size, layout_engine=ImageFont.Layout.RAQM)


def _background(photo: Path | None, w: int, h: int) -> tuple[Image.Image, float, bool]:
    """(image, luminance 0..1, photo_used). Falls back to a dark gradient if there is no/unreadable photo."""
    if photo is not None:
        try:
            img = ImageOps.exif_transpose(Image.open(photo)).convert("RGB")
            img = ImageOps.fit(img, (w, h), Image.LANCZOS, centering=(0.5, 0.40))
            return img, ImageStat.Stat(img.convert("L").resize((72, 96))).mean[0] / 255, True
        except Exception:  # noqa: BLE001
            pass
    grad = Image.linear_gradient("L").resize((w, h))
    img = Image.composite(Image.new("RGB", (w, h), _rgb("#16233b")), Image.new("RGB", (w, h), _rgb("#0b1424")), grad)
    return img, 0.12, False


def _scrim(img: Image.Image, luma: float) -> Image.Image:
    """Subtle dark gradient: clear on top, building up behind the text at the bottom; stronger on bright photos."""
    w, h = img.size
    strength = min(0.90, 0.78 + 0.25 * max(0.0, luma - 0.5))
    ramp = Image.linear_gradient("L").resize((w, h))  # 0 (top) -> 255 (bottom)
    bottom = ramp.point([int(255 * strength * (max(0.0, (v / 255 - 0.28) / 0.72) ** 1.5)) for v in range(256)])
    top = ImageOps.flip(ramp).point([int(255 * 0.38 * (max(0.0, (v / 255 - 0.80) / 0.20) ** 1.2)) for v in range(256)])
    img = Image.composite(Image.new("RGB", (w, h), (0, 0, 0)), img, bottom)
    img = Image.composite(Image.new("RGB", (w, h), (0, 0, 0)), img, top)  # keeps the category chip readable on bright skies
    flat = 0.05 + 0.14 * max(0.0, luma - 0.45)  # a faint overall tint so very bright photos do not glare
    return Image.blend(img, Image.new("RGB", (w, h), (0, 0, 0)), flat)


def _fit_headline(draw: ImageDraw.ImageDraw, text: str, w: int, max_lines: int) -> tuple[ImageFont.FreeTypeFont, list[str], int]:
    max_w = int(w * 0.86)
    for size in range(int(w * 0.088), int(w * 0.050), -2):
        font = _font("noto", size)
        lines = _wrap(draw, text, font, max_w)
        if len(lines) <= max_lines:
            return font, lines, int(size * 1.42)
    lines = lines[:max_lines]
    lines[-1] = lines[-1].rstrip(" .,;") + "…"
    return font, lines, int(size * 1.42)


def _clip_lines(draw: ImageDraw.ImageDraw, text: str, font, max_w: int, max_lines: int) -> list[str]:
    lines = _wrap(draw, text, font, max_w)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .,;") + "…"
    return lines


def render_card(*, headline: str, summary: str, source: str, category: str, photo: Path | None, credit: str, fmt: str, out: Path) -> tuple[int, bool]:
    """Write the card as JPEG to `out`. Returns (bytes, photo_used). Raises KeyError for an unknown format."""
    w, h = FORMATS[fmt]
    img, luma, used = _background(photo, w, h)
    img = _scrim(img, luma).convert("RGBA")
    pad = int(w * 0.07)
    probe = ImageDraw.Draw(Image.new("L", (10, 10)))
    max_lines = 5 if fmt == "story" else 4

    hfont, hlines, hlh = _fit_headline(probe, headline.strip(), w, max_lines)
    sfont = _font("tiro", int(w * 0.037))
    slines = _clip_lines(probe, summary.strip(), sfont, int(w * 0.86), 2) if summary.strip() else []
    slh = int(w * 0.037 * 1.55)
    ffont, cfont = _font("tiro", int(w * 0.029)), _font("tiro", int(w * 0.023))
    src = safe_text(source)
    foot = [(f"स्रोत: {src}" if src else "", ffont, 215)]
    if credit:
        foot.append((credit, cfont, 150))
    foot = [f for f in foot if f[0]]
    foot_h = sum(int(f[1].size * 1.5) for f in foot)

    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd, ld = ImageDraw.Draw(shadow), ImageDraw.Draw(layer)

    y = h - pad - foot_h
    for text, font, alpha in foot:
        ly = y
        sd.text((pad + 1, ly + 2), text, font=font, fill=(0, 0, 0, 200))
        ld.text((pad, ly), text, font=font, fill=(255, 255, 255, alpha))
        y += int(font.size * 1.5)

    y = h - pad - foot_h - int(w * 0.035) - len(slines) * slh  # summary block
    sy = y
    for line in slines:
        sd.text((pad + 1, sy + 2), line, font=sfont, fill=(0, 0, 0, 190))
        ld.text((pad, sy), line, font=sfont, fill=(255, 255, 255, 230))
        sy += slh

    y -= int(w * 0.03) + len(hlines) * hlh  # headline block
    hy = y
    for line in hlines:
        sd.text((pad + 2, hy + 4), line, font=hfont, fill=(0, 0, 0, 210))
        ld.text((pad, hy), line, font=hfont, fill=(255, 255, 255, 255))
        hy += hlh
    bar_y = y - int(w * 0.03)
    ld.rectangle((pad, bar_y - int(w * 0.011), pad + int(w * 0.12), bar_y), fill=_rgb(ACCENT) + (255,))  # accent bar above headline

    # category chip, top-left
    label = CATEGORY_LABEL.get(category, CATEGORY_LABEL["general"])
    chip_font = _font("noto", int(w * 0.034))
    tb = ld.textbbox((0, 0), label, font=chip_font)
    cw, ch = tb[2] - tb[0], tb[3] - tb[1]
    px, py = int(w * 0.030), int(w * 0.017)
    ld.rounded_rectangle((pad, pad, pad + cw + 2 * px, pad + ch + 2 * py + int(w * 0.012)), radius=int(w * 0.012), fill=_rgb(ACCENT) + (255,))
    ld.text((pad + px - tb[0], pad + py - tb[1] + int(w * 0.004)), label, font=chip_font, fill=(255, 255, 255, 255))

    img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(max(3, w // 300))))
    img = Image.alpha_composite(img, layer).convert("RGB")

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="newscard_") as td:
        part = Path(td) / "card.jpg"
        img.save(part, "JPEG", quality=90, optimize=True, progressive=True)
        shutil.move(str(part), str(out))  # only a complete file ever appears at the final path
    return out.stat().st_size, used
