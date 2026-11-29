"""Upload validation. The client's content-type and file name are never trusted: the type comes from the first bytes, and the file must
actually decode (Pillow for images, ffmpeg for video). Blocking functions; call via to_thread."""
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile
from PIL import Image, UnidentifiedImageError

from app.core.config import get_settings
from app.services.cartoon.render import ffmpeg_bin

MAX_PIXELS = 48_000_000  # decompression-bomb guard (a 48 MP photo is already larger than any phone camera default)
MIN_SIDE = 128
MAX_VIDEO_SIDE = 4096
CHUNK = 1024 * 256


class UploadError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


@dataclass
class Info:
    kind: str  # image | video
    ext: str  # jpg | png | webp | mp4 | mov
    width: int
    height: int
    duration_s: float = 0.0
    size_bytes: int = 0


def sniff(head: bytes) -> tuple[str, str] | None:
    """(kind, ext) from the leading bytes, or None."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image", "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image", "webp"
    if head[4:8] == b"ftyp":  # ISO base media: mp4 / mov
        return "video", "mov" if head[8:12] == b"qt  " else "mp4"
    return None


async def save_upload(file: UploadFile, dest_base: Path) -> tuple[Path, str, str, int]:
    """Stream the upload to `<dest_base>.part` (never into memory), enforce the size caps, return (path with real extension, kind, ext, size)."""
    s = get_settings()
    caps = {"image": s.stylize_max_image_mb * 1024 * 1024, "video": s.stylize_max_video_mb * 1024 * 1024}
    hard = max(caps.values())
    part = dest_base.with_suffix(".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    size, kind_ext = 0, None
    try:
        with part.open("wb") as out:
            while chunk := await file.read(CHUNK):
                if kind_ext is None:
                    kind_ext = sniff(chunk[:16])
                    if kind_ext is None:
                        raise UploadError(415, "unsupported_type", "सिर्फ़ JPG, PNG, WEBP फ़ोटो या MP4/MOV वीडियो चलेगा।")
                size += len(chunk)
                if size > caps[kind_ext[0]] or size > hard:
                    mb = s.stylize_max_image_mb if kind_ext[0] == "image" else s.stylize_max_video_mb
                    raise UploadError(413, "too_large", f"फ़ाइल बहुत बड़ी है (अधिकतम {mb} MB)।")
                out.write(chunk)
        if kind_ext is None or size == 0:
            raise UploadError(422, "empty_file", "फ़ाइल खाली है।")
        final = dest_base.with_suffix("." + kind_ext[1])
        part.replace(final)
        return final, kind_ext[0], kind_ext[1], size
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def inspect_image(path: Path) -> tuple[int, int]:
    try:
        with Image.open(path) as im:
            w, h = im.size
            if im.getexif().get(0x0112) in (5, 6, 7, 8):  # phone photos: pixels are stored sideways, the EXIF flag says "rotate"
                w, h = h, w
            if w * h > MAX_PIXELS:
                raise UploadError(422, "too_many_pixels", "फ़ोटो का रिज़ॉल्यूशन बहुत ज़्यादा है।")
            im.load()  # a truncated / corrupt file fails here
    except UploadError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as e:
        raise UploadError(422, "corrupt_file", "यह फ़ोटो खुल नहीं रही। कोई दूसरी फ़ोटो चुनें।") from e
    if min(w, h) < MIN_SIDE:
        raise UploadError(422, "too_small", f"फ़ोटो बहुत छोटी है (कम से कम {MIN_SIDE}px)।")
    return w, h


def inspect_video(path: Path) -> tuple[int, int, float]:
    """(width, height, seconds) as displayed (rotation applied). Rejects unreadable, too long / short, huge or stream-less files."""
    s, ff = get_settings(), ffmpeg_bin()
    if not ff:
        raise UploadError(503, "unavailable", "यह सुविधा अभी उपलब्ध नहीं है।")
    bad = UploadError(422, "corrupt_file", "यह वीडियो खुल नहीं रहा। कोई दूसरा वीडियो चुनें।")
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, timeout=60)
        text = r.stderr.decode("utf-8", "replace")
        d = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
        v = re.search(r"Stream #\d+:\d+[^\n]*Video:[^\n]*?(\d{2,5})x(\d{2,5})", text)
        if not d or not v:
            raise bad
        dur = int(d[1]) * 3600 + int(d[2]) * 60 + float(d[3])
        w, h = int(v[1]), int(v[2])
        rot = re.search(r"rotation of (-?\d+(?:\.\d+)?) degrees", text)
        if rot and round(abs(float(rot[1]))) % 180 == 90:
            w, h = h, w  # phone clips are stored sideways with a rotation flag; ffmpeg autorotates when decoding
        if dur > s.stylize_video_max_seconds + 0.25:
            raise UploadError(422, "too_long", f"वीडियो {s.stylize_video_max_seconds:g} सेकंड से लंबा है।")
        if dur < s.stylize_min_video_seconds:
            raise UploadError(422, "too_short", "वीडियो बहुत छोटा है।")
        if min(w, h) < MIN_SIDE or max(w, h) > MAX_VIDEO_SIDE:
            raise UploadError(422, "bad_resolution", "वीडियो का साइज़ सपोर्टेड नहीं है।")
        t = subprocess.run([ff, "-v", "error", "-i", str(path), "-frames:v", "1", "-f", "null", "-"], capture_output=True, timeout=120)
        if t.returncode != 0:  # the header parses but the first frame does not decode
            raise bad
        return w, h, dur
    except subprocess.TimeoutExpired as e:
        raise bad from e


def inspect(path: Path, kind: str, ext: str, size: int) -> Info:
    if kind == "image":
        w, h = inspect_image(path)
        return Info("image", ext, w, h, 0.0, size)
    w, h, dur = inspect_video(path)
    return Info("video", ext, w, h, round(dur, 2), size)
