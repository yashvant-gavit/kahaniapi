"""Pillow / ffmpeg steps of the stylize pipeline. Blocking; call via to_thread. Every video written here is silent (`-an`)."""
import io
import math
from pathlib import Path

from PIL import Image, ImageOps

from app.core.config import get_settings
from app.services.cartoon.render import RenderError, _motion, _run, ffmpeg_bin

# aspect ratios the image providers accept (Gemini list); the result is cover-cropped to the exact original ratio afterwards
ASPECTS = {"1:1": 1.0, "2:3": 2 / 3, "3:2": 3 / 2, "3:4": 3 / 4, "4:3": 4 / 3, "4:5": 4 / 5, "5:4": 5 / 4, "9:16": 9 / 16, "16:9": 16 / 9, "21:9": 21 / 9}


def nearest_aspect(w: int, h: int) -> str:
    r = w / h
    return min(ASPECTS, key=lambda k: abs(math.log(ASPECTS[k] / r)))


def _even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


def work_size(w: int, h: int) -> tuple[int, int]:
    """Size sent to the provider / used for the result: long side <= STYLIZE_MAX_SIDE, even numbers (H.264 needs them)."""
    m = get_settings().stylize_max_side
    k = min(1.0, m / max(w, h))
    return _even(w * k), _even(h * k)


def load_clean(src: Path | bytes, size: tuple[int, int]) -> Image.Image:
    """Open, apply EXIF rotation, drop all metadata (GPS etc. never leaves the server), resize to `size`."""
    im = Image.open(io.BytesIO(src) if isinstance(src, bytes) else src)
    im = ImageOps.exif_transpose(im).convert("RGB")
    return im.resize(size, Image.LANCZOS) if im.size != size else im


def to_png(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def fit_result(provider_bytes: bytes, size: tuple[int, int]) -> Image.Image:
    """Provider picture (nearest supported ratio) -> exactly the original's shape, a small centred crop at most."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(provider_bytes))).convert("RGB")
    return ImageOps.fit(im, size, Image.LANCZOS, centering=(0.5, 0.45))


def extract_frames(src: Path, out_dir: Path) -> list[Path]:
    """Key frames: STYLIZE_VIDEO_KEY_FPS per second, at most STYLIZE_VIDEO_MAX_FRAMES, long side <= STYLIZE_MAX_SIDE. Audio is ignored (-an)."""
    s, ff = get_settings(), ffmpeg_bin()
    if not ff:
        raise RenderError("ffmpeg not found")
    out_dir.mkdir(parents=True, exist_ok=True)
    m = s.stylize_max_side
    vf = f"fps={s.stylize_video_key_fps},scale='if(gt(iw,ih),min(iw,{m}),-2)':'if(gt(iw,ih),-2,min(ih,{m}))'"
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-an", "-vf", vf, "-frames:v", str(s.stylize_video_max_frames),
          "-q:v", "2", str(out_dir / "f%03d.jpg")])
    frames = sorted(out_dir.glob("f*.jpg"))
    if not frames:
        raise RenderError("no frames could be extracted")
    return frames


def encode_video(frames_dir: Path, count: int, size: tuple[int, int], out: Path) -> None:
    """Restyled key frames -> silent H.264 MP4. The in-between frames are blended (or motion-interpolated) to STYLIZE_OUTPUT_FPS."""
    s, ff = get_settings(), ffmpeg_bin()
    if not ff:
        raise RenderError("ffmpeg not found")
    w, h = size
    mode = "mci" if s.stylize_interpolation == "mci" else "blend"
    key = s.stylize_video_key_fps
    seconds = count / key  # every key frame stands for 1/key s
    # minterpolate stops about one key-frame interval early, so the last frame is held for 1 s first and the output is cut to `seconds`
    vf = (f"scale={w}:{h}:flags=lanczos,tpad=stop_mode=clone:stop_duration={max(1.0, 2 / key):.2f},"
          f"minterpolate=fps={s.stylize_output_fps}:mi_mode={mode},format=yuv420p")
    tmp = out.with_suffix(".part.mp4")
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-framerate", str(key), "-i", str(frames_dir / "s%03d.png"), "-vf", vf,
          "-t", f"{seconds:.3f}", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp)], timeout=900)
    tmp.replace(out)


def animate_image(png: Path, size: tuple[int, int], seconds: float, out: Path) -> None:
    """Still cartoon -> a short silent clip with a slow zoom (Ken Burns). The source is 2x so the motion stays smooth."""
    s, ff = get_settings(), ffmpeg_bin()
    if not ff:
        raise RenderError("ffmpeg not found")
    w, h = size
    fps = s.stylize_output_fps
    n = max(1, round(seconds * fps))
    z, x = _motion("zoom_in", n)
    big = png.with_name(png.stem + "_2x.png")
    Image.open(png).convert("RGB").resize((w * 2, h * 2), Image.LANCZOS).save(big, "PNG")
    tmp = out.with_suffix(".part.mp4")
    vf = (f"zoompan=z='{z}':x='{x}':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={fps},"
          f"fade=t=in:st=0:d=0.3,fade=t=out:st={max(seconds - 0.4, 0):.2f}:d=0.4,format=yuv420p")
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-framerate", str(fps), "-loop", "1", "-t", f"{seconds:.2f}", "-i", str(big), "-vf", vf,
          "-t", f"{seconds:.2f}", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp)])
    tmp.replace(out)
    big.unlink(missing_ok=True)
