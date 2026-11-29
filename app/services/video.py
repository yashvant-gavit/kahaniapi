"""Video status (.mp4): vertical 9:16, no audio, Hindi text fading in line by line over an animated gradient.

Pipeline: Pillow draws the background + one transparent PNG layer per line (Devanagari shaping via Raqm, bundled fonts)
-> one ffmpeg call animates (slow pan, fade-in per line, fade out) and encodes H.264 (yuv420p, faststart).
Needs: ffmpeg on PATH (or FFMPEG_PATH). Fonts are bundled in app/assets/fonts.
"""
import asyncio
import hashlib
import logging
import random
import re
import shutil
import subprocess
import tempfile
import time
import weakref
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat, features
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.models import Content, Generation, Photo, Video, utcnow

log = logging.getLogger(__name__)

FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
FONTS = {"noto": FONT_DIR / "NotoSansDevanagari-Bold.ttf", "tiro": FONT_DIR / "TiroDevanagariHindi-Regular.ttf"}


@dataclass(frozen=True)
class Style:
    id: str
    name: str
    mood: str
    top: str
    bottom: str
    text: str
    accent: str
    font: str


STYLES: dict[str, Style] = {s.id: s for s in [
    Style("romantic_rose", "गुलाबी इश्क़", "romantic", "#4a0d2f", "#d6336c", "#fff5f8", "#ffb3c8", "noto"),
    Style("romantic_night", "इश्क़ की रात", "romantic", "#1b1035", "#6a3a8c", "#ffffff", "#e0b3ff", "tiro"),
    Style("sad_midnight", "आधी रात", "sad", "#0b1220", "#2b3a55", "#e8eef7", "#8fa6c7", "tiro"),
    Style("sad_rain", "बरसात", "sad", "#1c2a33", "#4a6572", "#f0f4f6", "#a9c1cc", "noto"),
    Style("god_saffron", "केसरिया", "god", "#7a2d00", "#ff9933", "#fffaf0", "#ffe0a3", "noto"),
    Style("god_gold", "सुनहरी भक्ति", "god", "#2b1a05", "#b8860b", "#fff8e1", "#ffd54f", "tiro"),
    Style("love_sunset", "सुनहरी शाम", "love", "#5b1a3a", "#ff7043", "#fff7f0", "#ffc9a8", "noto"),
    Style("love_blush", "गुलाबी अपनापन", "love", "#6d1f45", "#e57399", "#ffffff", "#ffd1dc", "tiro"),
]}


def default_style(mood: str) -> str:
    return next(s.id for s in STYLES.values() if s.mood == mood)


class RenderError(Exception):
    pass


def _ffmpeg() -> str | None:
    p = get_settings().ffmpeg_path
    return shutil.which(p) or (p if Path(p).is_file() else None)


def video_ready() -> bool:
    return bool(_ffmpeg()) and all(f.exists() for f in FONTS.values()) and features.check("raqm")


# ---------- image layers (Pillow) ----------------------------------------------------------------------------------

def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _background(style: Style, w: int, h: int, seed: str) -> Image.Image:
    """Vertical gradient + soft bokeh + vignette. Bigger than the frame so ffmpeg can pan across it."""
    mask = Image.linear_gradient("L").resize((w, h))  # black (top) -> white (bottom)
    img = Image.composite(Image.new("RGB", (w, h), _rgb(style.bottom)), Image.new("RGB", (w, h), _rgb(style.top)), mask).convert("RGBA")
    rnd = random.Random(int(hashlib.md5(seed.encode()).hexdigest()[:8], 16))
    bokeh = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(bokeh)
    ar, ag, ab = _rgb(style.accent)
    for _ in range(16):
        r = rnd.randint(int(w * 0.04), int(w * 0.16))
        x, y = rnd.randint(0, w), rnd.randint(0, h)
        d.ellipse((x - r, y - r, x + r, y + r), fill=(ar, ag, ab, rnd.randint(16, 44)))
    img = Image.alpha_composite(img, bokeh.filter(ImageFilter.GaussianBlur(max(6, w // 90))))
    vign = Image.new("L", (w, h), 0)
    ImageDraw.Draw(vign).ellipse((-w * 0.25, -h * 0.1, w * 1.25, h * 1.1), fill=255)
    vign = vign.filter(ImageFilter.GaussianBlur(w // 4))
    dark = Image.new("RGBA", (w, h), (0, 0, 0, 110))
    img = Image.composite(img, Image.alpha_composite(img, dark), vign)
    return img.convert("RGB")


def _label_font(text: str, size: int):
    """Small Latin labels (credit, watermark) need a font with Latin glyphs: Noto Devanagari has none, Tiro has both."""
    key = "tiro" if text.isascii() else "noto"
    return ImageFont.truetype(str(FONTS[key]), size, layout_engine=ImageFont.Layout.RAQM)


def _photo_background(path: Path, style: Style, w: int, h: int) -> tuple[Image.Image, float]:
    """Stock photo -> 9:16 cover crop, tinted toward the style colour, with an adaptive dark scrim so white text is always
    readable (brighter photo = darker scrim, extra darkening behind the text block). Returns (image, max zoom).
    The zoom is limited so the animation never enlarges the photo beyond its real resolution."""
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    sw, sh = img.size
    if sh * w > sw * h:  # taller than 9:16 -> crop height (keep a bit above centre: sky/subject)
        ch, cw = round(sw * h / w), sw
        top = int((sh - ch) * 0.42)
        img = img.crop((0, top, cw, top + ch))
    else:
        cw, ch = round(sh * w / h), sh
        left = (sw - cw) // 2
        img = img.crop((left, 0, left + cw, ch))
    zmax = min(cw / w, ch / h)  # how far we can zoom in before the crop is smaller than the output
    if cw > 2 * w:  # plenty of pixels: 2x output is enough for smooth sub-pixel zoom, keeps ffmpeg fast
        img = img.resize((2 * w, 2 * h), Image.LANCZOS)
    img = Image.blend(img, Image.new("RGB", img.size, _rgb(style.top)), 0.12)
    luma = ImageStat.Stat(img.convert("L").resize((72, 128))).mean[0] / 255
    base = min(0.52, max(0.14, 0.14 + 0.60 * max(0.0, luma - 0.25)))  # the text has its own shadow: keep the photo vivid
    iw, ih = img.size
    band = Image.new("L", (iw, ih), 0)
    ImageDraw.Draw(band).rectangle((0, int(ih * 0.22), iw, int(ih * 0.72)), fill=int(255 * 0.14))
    band = band.filter(ImageFilter.GaussianBlur(ih // 10))
    alpha = ImageChops.add(Image.new("L", (iw, ih), int(255 * base)), band)
    img = Image.composite(Image.new("RGB", (iw, ih), (0, 0, 0)), img, alpha)
    return img, max(1.0, min(1.10, zmax))


def _greedy(draw: ImageDraw.ImageDraw, words: list[str], font, max_w: float) -> list[str]:
    lines, cur = [], ""
    for wd in words:
        trial = f"{cur} {wd}".strip()
        if cur and draw.textlength(trial, font=font) > max_w:
            lines.append(cur)
            cur = wd
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    """Wrap to max_w with the fewest lines, then narrow the width as far as the line count allows: balanced lines
    instead of a long line followed by an orphan word."""
    words = text.split()
    if not words:
        return [text]
    lines = _greedy(draw, words, font, max_w)
    if len(lines) > 1:
        lo, hi = max_w * 0.5, float(max_w)
        for _ in range(8):
            mid = (lo + hi) / 2
            if len(_greedy(draw, words, font, mid)) == len(lines):
                hi = mid
            else:
                lo = mid
        lines = _greedy(draw, words, font, hi)
    return lines


def _layout(style: Style, text: str, w: int, h: int):
    """Pick the largest font size where all lines fit. Returns (font, groups, line_height) where groups = wrapped lines
    per source line. If even the smallest size does not fit, the text is cut with an ellipsis so nothing runs off-screen."""
    src = [ln.strip() for ln in text.replace("\r", "").split("\n") if ln.strip()] or [text.strip()]
    probe = ImageDraw.Draw(Image.new("L", (10, 10)))
    max_w, max_h = int(w * 0.82), int(h * 0.52)
    for size in range(int(w * 0.13), int(w * 0.04), -2):
        font = ImageFont.truetype(str(FONTS[style.font]), size, layout_engine=ImageFont.Layout.RAQM)
        groups = [_wrap(probe, ln, font, max_w) for ln in src]
        lh = int(size * 1.6)
        if sum(len(g) for g in groups) * lh <= max_h:
            return font, groups, lh
    # too long even at the smallest size: keep what fits and end with an ellipsis
    budget, kept = max(1, max_h // lh), []
    for g in groups:
        if budget <= 0:
            break
        kept.append(g[:budget])
        budget -= len(g)
    kept[-1][-1] = kept[-1][-1].rstrip(" .,;") + "…"
    return font, kept, lh


def _merge_groups(groups: list[list[str]], limit: int = 6) -> list[list[str]]:
    while len(groups) > limit:  # merge neighbours so we never need more than `limit` fade steps
        i = min(range(len(groups) - 1), key=lambda k: len(groups[k]) + len(groups[k + 1]))
        groups[i:i + 2] = [groups[i] + groups[i + 1]]
    return groups


def _text_layers(style: Style, text: str, w: int, h: int, watermark: str, tmp: Path, credit: str = "") -> list[Path]:
    font, groups, lh = _layout(style, text, w, h)
    groups = _merge_groups(groups)
    total_lines = sum(len(g) for g in groups)
    y = int(h * 0.47 - total_lines * lh / 2)
    shadow_blur = max(3, w // 140)
    paths: list[Path] = []

    # layer 0: ornament (thin line + diamond above and below the block) + optional watermark
    orn = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(orn)
    ac = _rgb(style.accent) + (210,)
    for yy in (y - int(lh * 0.55), y + total_lines * lh + int(lh * 0.25)):
        od.line((w // 2 - w // 6, yy, w // 2 - 18, yy), fill=ac, width=3)
        od.line((w // 2 + 18, yy, w // 2 + w // 6, yy), fill=ac, width=3)
        od.polygon([(w // 2, yy - 9), (w // 2 + 9, yy), (w // 2, yy + 9), (w // 2 - 9, yy)], fill=ac)
    if watermark:
        od.text((w // 2, h - int(h * 0.06)), watermark, font=_label_font(watermark, max(22, w // 22)), fill=(255, 255, 255, 150), anchor="ms")
    if credit:  # photographer credit (Pexels asks for it); small and quiet, below the watermark
        od.text((w // 2, h - int(h * 0.022)), credit, font=_label_font(credit, max(16, w // 36)), fill=(255, 255, 255, 120), anchor="ms")
    p = tmp / "layer_0.png"
    orn.save(p)
    paths.append(p)

    cur_y = y
    for i, g in enumerate(groups, start=1):
        sh = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        main = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sd, md = ImageDraw.Draw(sh), ImageDraw.Draw(main)
        for k, line in enumerate(g):
            ly = cur_y + k * lh
            sd.text((w // 2 + 2, ly + 4), line, font=font, fill=(0, 0, 0, 170), anchor="ma")
            md.text((w // 2, ly), line, font=font, fill=_rgb(style.text) + (255,), anchor="ma")
        layer = Image.alpha_composite(sh.filter(ImageFilter.GaussianBlur(shadow_blur)), main)
        p = tmp / f"layer_{i}.png"
        layer.save(p)
        paths.append(p)
        cur_y += len(g) * lh
    return paths


# ---------- ffmpeg -------------------------------------------------------------------------------------------------

def _build_cmd(ffmpeg: str, bg: Path, layers: list[Path], out: Path, w: int, h: int, w2: int, h2: int, dur: int, fps: int,
               zoom_to: float | None = None) -> list[str]:
    """zoom_to=None: gradient background panned with crop. zoom_to=1.08: photo background, slow Ken-Burns zoom with a gentle
    sideways drift (zoompan on a 2x image so motion is smooth, not 1-pixel steps)."""
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-framerate", str(fps), "-loop", "1", "-t", str(dur), "-i", str(bg)]
    for lp in layers:
        cmd += ["-framerate", str(fps), "-loop", "1", "-t", str(dur), "-i", str(lp)]
    n = len(layers) - 1  # layer 0 is the ornament; 1..n are text lines
    start0, span = 0.4, min(1.4, max(0.6, (dur - 0.8 - 3.0) / max(n, 1)))
    if zoom_to is None:
        parts = [f"[0:v]crop=w={w}:h={h}:x='({w2}-{w})*t/{dur}':y='({h2}-{h})*t/{dur}'[v0]"]
    else:
        n = dur * fps
        parts = [f"[0:v]zoompan=z='1+({zoom_to:.4f}-1)*on/{n}':x='(iw-iw/zoom)*(0.35+0.30*on/{n})':y='(ih-ih/zoom)*0.5'"
                 f":d=1:s={w}x{h}:fps={fps}[v0]"]
    for i in range(len(layers)):
        st = start0 if i == 0 else 0.8 + (i - 1) * span
        parts.append(f"[{i + 1}:v]format=rgba,fade=t=in:st={st:.2f}:d=0.9:alpha=1[l{i}]")
    prev = "v0"
    for i in range(len(layers)):
        parts.append(f"[{prev}][l{i}]overlay=0:0:format=auto[v{i + 1}]")
        prev = f"v{i + 1}"
    parts.append(f"[{prev}]fade=t=in:st=0:d=0.5,fade=t=out:st={dur - 0.6:.2f}:d=0.6,format=yuv420p[out]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "[out]", "-t", str(dur), "-r", str(fps), "-an",
            "-c:v", "libx264", "-preset", "veryfast" if zoom_to is None else "faster", "-crf", "23" if zoom_to is None else "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    return cmd


def render_sync_ex(text: str, style_id: str, out: Path, *, watermark: str = "", seed: str = "", seconds: int | None = None,
                   photo: Path | None = None, credit: str = "") -> tuple[int, bool]:
    """Blocking render. Returns (file size, whether the photo was used). A missing/unreadable photo falls back to the gradient
    background instead of failing the render. Raises RenderError."""
    s = get_settings()
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        raise RenderError("ffmpeg not found (install it or set FFMPEG_PATH)")
    style = STYLES.get(style_id) or STYLES[default_style("love")]
    w, h, dur, fps = s.video_width, s.video_height, seconds or s.video_seconds, s.video_fps
    w2, h2 = int(w * 1.15) // 2 * 2, int(h * 1.15) // 2 * 2
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vid_") as td:
        tmp = Path(td)
        bg = tmp / "bg.png"
        zoom_to = None
        if photo is not None:
            try:
                img, zoom_to = _photo_background(photo, style, w, h)
                img.save(bg)
            except Exception:  # noqa: BLE001  file missing / corrupt: still deliver a video
                log.exception("photo background failed (%s), using gradient", photo)
                zoom_to = None
        if zoom_to is None:
            _background(style, w2, h2, seed or text).save(bg)
        layers = _text_layers(style, text, w, h, watermark, tmp, credit if zoom_to is not None else "")
        part = tmp / "out.mp4"
        cmd = _build_cmd(ffmpeg, bg, layers, part, w, h, w2, h2, dur, fps, zoom_to)
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=240)
        except subprocess.TimeoutExpired as e:
            raise RenderError("ffmpeg timed out") from e
        if r.returncode != 0 or not part.exists():
            raise RenderError(r.stderr.decode("utf-8", "replace")[-400:] or "ffmpeg failed")
        shutil.move(str(part), str(out))  # only a complete file ever appears at the final path
    return out.stat().st_size, zoom_to is not None


def render_sync(text: str, style_id: str, out: Path, **kw) -> int:
    return render_sync_ex(text, style_id, out, **kw)[0]


_SENT = re.compile(r"(?<=[।!?\.])\s+")


def story_teaser(c: Content, limit: int = 150) -> str:
    """Short hook for a kahani episode (a 10-second video cannot hold the story): its summary, else the first sentences."""
    src = ((c.meta or {}).get("summary") or c.body or "").strip()
    out = ""
    for sent in _SENT.split(src):
        if out and len(out) + len(sent) + 1 > limit:
            break
        out = f"{out} {sent}".strip()
    out = out or src
    if len(out) > limit:
        out = out[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;।.") + "…"
    return out


def selftest() -> dict:
    """For the admin health endpoint: tiny real render, so you know ffmpeg + fonts + Hindi shaping all work here."""
    info = {"ffmpeg": _ffmpeg(), "fonts": {k: v.exists() for k, v in FONTS.items()}, "raqm": features.check("raqm")}
    if not video_ready():
        return {**info, "ok": False, "error": "ffmpeg, fonts or raqm missing"}
    t0 = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as td:
            size = render_sync("क्षमा श्रद्धा द्वारा\nज़िंदगी", "romantic_rose", Path(td) / "t.mp4", seconds=2)
    except RenderError as e:
        return {**info, "ok": False, "error": str(e)}
    return {**info, "ok": True, "sample_bytes": size, "seconds": round(time.monotonic() - t0, 2)}


# ---------- job: DB + concurrency ----------------------------------------------------------------------------------

_sems: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_tasks: set[asyncio.Task] = set()


def _sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _sems:
        _sems[loop] = asyncio.Semaphore(max(1, get_settings().video_max_concurrent))
    return _sems[loop]


def media_root() -> Path:
    return Path(get_settings().media_dir)


def video_url(file_name: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/media/videos/{file_name}"


async def run_render(video_id) -> None:
    """Render one Video row. Never raises; failures are stored on the row and the quota use is refunded."""
    async with _sem():
        async with get_sessionmaker()() as session:
            v = await session.get(Video, video_id)
            if v is None or v.status not in ("queued", "rendering"):
                return
            c = await session.get(Content, v.content_id)
            v.status = "rendering"
            await session.commit()
            try:
                wm = get_settings().video_watermark_text if v.watermark else ""
                name = f"{v.id}.mp4"
                photo = await session.get(Photo, v.photo_id) if v.photo_id else None
                path = media_root() / "photos" / photo.file_name if photo else None
                burn = (v.credit or "") if get_settings().video_credit_in_video else ""
                text = story_teaser(c) if c.type == "kahani" else c.body
                size, used = await asyncio.to_thread(
                    render_sync_ex, text, v.style, media_root() / "videos" / name,
                    watermark=wm, seed=str(c.id), photo=path, credit=burn,
                )
                if photo is not None and not used:  # unusable photo: stop picking it, and claim no credit for a picture that is not there
                    photo.status = "rejected"
                    v.photo_id, v.credit, v.credit_url = None, None, None
                v.status, v.file_name, v.size_bytes = "ready", name, size
                v.duration_s = get_settings().video_seconds
            except Exception as e:  # noqa: BLE001
                log.exception("video render failed id=%s", video_id)
                v.status, v.error = "failed", str(e)[-500:]
                await session.execute(delete(Generation).where(Generation.kind == "video", Generation.input_text == str(v.id)))
            v.finished_at = utcnow()
            await session.commit()


def spawn_render(video_id) -> None:
    t = asyncio.create_task(run_render(video_id))
    _tasks.add(t)  # keep a strong reference until done
    t.add_done_callback(_tasks.discard)


async def cleanup_old(session: AsyncSession) -> dict:
    """Delete rendered files older than VIDEO_RETENTION_DAYS (they can be re-rendered on demand)."""
    cutoff = utcnow() - timedelta(days=get_settings().video_retention_days)
    rows = list((await session.execute(select(Video).where(Video.status == "ready", Video.finished_at < cutoff))).scalars())
    removed = 0
    for v in rows:
        try:
            (media_root() / "videos" / (v.file_name or "")).unlink(missing_ok=True)
            removed += 1
        except OSError:
            log.exception("could not delete %s", v.file_name)
            continue
        v.status = "expired"
    await session.commit()
    return {"expired": removed}
