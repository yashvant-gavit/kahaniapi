"""Soft background music. Your own royalty-free tracks in MUSIC_DIR are used if present (their licence is your responsibility);
otherwise a calm ambient pad is generated with ffmpeg, so there is never a copyright question and the pipeline never needs a download."""
import hashlib
import logging
import subprocess
from pathlib import Path

from app.core.config import get_settings

log = logging.getLogger(__name__)
EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".aac"}


def pick_track(seed: str) -> Path | None:
    d = Path(get_settings().music_dir)
    files = sorted(p for p in d.glob("*") if p.suffix.lower() in EXTS) if d.is_dir() else []
    return files[int(hashlib.md5(seed.encode()).hexdigest()[:8], 16) % len(files)] if files else None


def generate_pad(ffmpeg: str, seconds: float, out: Path) -> Path:
    """A slow C-major drone (C3 G3 C4 E4 G4) with gentle tremolo, low-pass and echo: warm, calm, unobtrusive."""
    notes = (130.81, 196.00, 261.63, 329.63, 392.00)
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    for f in notes:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={f}:sample_rate=44100:duration={seconds:.2f}"]
    graph = ("[0][1][2][3][4]amix=inputs=5:normalize=0,tremolo=f=0.12:d=0.35,lowpass=f=1100,aecho=0.8:0.7:600:0.3,"
             f"volume=0.8,afade=t=in:d=2,afade=t=out:st={max(seconds - 2.5, 0):.2f}:d=2.5[a]")
    cmd += ["-filter_complex", graph, "-map", "[a]", "-ar", "44100", "-ac", "2", str(out)]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-300:])
    return out


def music_for(ffmpeg: str, seed: str, seconds: float, work: Path) -> Path:
    return pick_track(seed) or generate_pad(ffmpeg, seconds, work / "music_pad.wav")
