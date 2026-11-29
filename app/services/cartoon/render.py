"""ffmpeg stage: per-scene clip (Ken Burns + captions) -> voice track -> final MP4 (voice + ducked music). Blocking; call via to_thread."""
import re
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageOps

from app.core.config import get_settings


class RenderError(Exception):
    pass


def ffmpeg_bin() -> str | None:
    p = get_settings().ffmpeg_path
    return shutil.which(p) or (p if Path(p).is_file() else None)


def _run(cmd: list[str], timeout: int = 600) -> None:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RenderError("ffmpeg timed out") from e
    if r.returncode != 0:
        raise RenderError(r.stderr.decode("utf-8", "replace")[-400:] or "ffmpeg failed")


def media_duration(path: Path) -> float:
    """Length of an audio/video file via `ffmpeg -i` (works even where ffprobe is not installed)."""
    ff = ffmpeg_bin()
    if not ff:
        raise RenderError("ffmpeg not found")
    r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, timeout=60)
    m = re.search(rb"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    if not m:
        raise RenderError(f"cannot read duration of {path.name}")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


def prepare_image(src: bytes, out: Path, w: int, h: int, scale: int = 2) -> None:
    """Any provider image -> 9:16 cover crop at `scale`x the output size (zoompan needs headroom for smooth sub-pixel motion)."""
    import io

    img = ImageOps.exif_transpose(Image.open(io.BytesIO(src))).convert("RGB")
    ImageOps.fit(img, (w * scale, h * scale), Image.LANCZOS, centering=(0.5, 0.45)).save(out, "PNG")


def _motion(camera: str, n: int) -> tuple[str, str]:
    """zoompan (z, x) expressions for a camera move over n frames. All moves are slow and stay inside the picture."""
    if camera == "zoom_out":
        return f"1.14-0.14*on/{n}", "iw/2-(iw/zoom/2)"
    if camera == "pan_left":
        return "1.10", f"(iw-iw/zoom)*(1-on/{n})"
    if camera == "pan_right":
        return "1.10", f"(iw-iw/zoom)*on/{n}"
    return f"1+0.14*on/{n}", "iw/2-(iw/zoom/2)"  # zoom_in


def scene_clip(bg: Path, camera: str, captions: list[tuple[Path, float, float]], seconds: float, out: Path) -> None:
    s, ff = get_settings(), ffmpeg_bin()
    if not ff:
        raise RenderError("ffmpeg not found")
    w, h, fps = s.cartoon_width, s.cartoon_height, s.cartoon_fps
    n = max(1, round(seconds * fps))
    z, x = _motion(camera, n)
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-framerate", str(fps), "-loop", "1", "-t", f"{seconds:.3f}", "-i", str(bg)]
    for png, _, _ in captions:
        cmd += ["-framerate", str(fps), "-loop", "1", "-t", f"{seconds:.3f}", "-i", str(png)]
    parts = [f"[0:v]zoompan=z='{z}':x='{x}':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={fps},"
             f"fade=t=in:st=0:d=0.25,fade=t=out:st={max(seconds - 0.3, 0):.3f}:d=0.3[v0]"]
    prev = "v0"
    for i, (_, a, b) in enumerate(captions, start=1):
        parts.append(f"[{prev}][{i}:v]overlay=0:0:enable='between(t,{a:.3f},{b:.3f})'[v{i}]")
        prev = f"v{i}"
    parts.append(f"[{prev}]format=yuv420p[out]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "[out]", "-t", f"{seconds:.3f}", "-r", str(fps), "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(out)]
    _run(cmd)


def scene_audio(narration: Path, lead: float, seconds: float, out: Path) -> None:
    """Narration placed `lead` seconds into a track exactly `seconds` long (silence before/after), so voice, captions and clip line up."""
    ff = ffmpeg_bin()
    ms = int(lead * 1000)
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(narration), "-af", f"adelay={ms}|{ms},apad=whole_dur={seconds:.3f}",
          "-t", f"{seconds:.3f}", "-ar", "44100", "-ac", "2", str(out)])


def _list_file(paths: list[Path], out: Path) -> Path:
    out.write_text("".join(f"file '{p.as_posix()}'\n" for p in paths), encoding="utf-8")
    return out


def final_mix(clips: list[Path], voices: list[Path], music: Path | None, total: float, out: Path, work: Path) -> None:
    """Concatenate scene clips (stream copy) + voice, mix in soft music that dips under the voice, encode AAC, faststart."""
    ff = ffmpeg_bin()
    vl, al = _list_file(clips, work / "clips.txt"), _list_file(voices, work / "voices.txt")
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(vl), "-f", "concat", "-safe", "0", "-i", str(al)]
    if music is not None:
        vol = get_settings().cartoon_music_volume
        cmd += ["-stream_loop", "-1", "-i", str(music)]
        graph = (f"[2:a]atrim=0:{total:.3f},asetpts=PTS-STARTPTS,volume={vol:.3f},afade=t=in:d=1.5,afade=t=out:st={max(total - 2.0, 0):.3f}:d=2[m];"
                 "[1:a]asplit=2[v1][v2];[m][v1]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=500[duck];"
                 "[v2][duck]amix=inputs=2:duration=first:normalize=0[a]")
        cmd += ["-filter_complex", graph, "-map", "0:v", "-map", "[a]"]
    else:
        cmd += ["-map", "0:v", "-map", "1:a"]
    cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-t", f"{total:.3f}", "-movflags", "+faststart", str(out.with_suffix(".part.mp4"))]
    _run(cmd)
    out.with_suffix(".part.mp4").replace(out)  # only a complete file ever appears at the final path
