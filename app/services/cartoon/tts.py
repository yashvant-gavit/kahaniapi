"""Voice-over providers. One method: text -> audio bytes + word timings (used for synced captions).

ElevenLabs: official REST endpoint that returns audio and character-level timings.
edge-tts:   free, unofficial Microsoft Edge voices (pip install edge-tts); fine for testing, but it is not an official API,
            so use ElevenLabs (or another paid TTS) for a production app.
"""
import base64
import io
import logging
import math
import struct
import wave
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.core.config import get_settings

log = logging.getLogger(__name__)


class TTSError(Exception):
    pass


@dataclass
class Word:
    text: str
    start: float  # seconds from the start of this scene's audio
    end: float


@dataclass
class Speech:
    audio: bytes
    ext: str  # "mp3" | "wav"
    words: list[Word]


class TTSProvider(Protocol):
    name: str

    async def synthesize(self, text: str, language: str) -> Speech: ...


def words_from_chars(chars: list[str], starts: list[float], ends: list[float]) -> list[Word]:
    """Group ElevenLabs' per-character alignment into words (split on whitespace)."""
    words, cur, t0, t1 = [], "", 0.0, 0.0
    for ch, a, b in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                words.append(Word(cur, t0, t1))
                cur = ""
            continue
        if not cur:
            t0 = a
        cur, t1 = cur + ch, b
    if cur:
        words.append(Word(cur, t0, t1))
    return words


def spread_words(text: str, start: float, end: float) -> list[Word]:
    """Words of a sentence whose only known timing is (start, end): share the time in proportion to word length."""
    parts = text.split()
    total = sum(len(p) for p in parts) or 1
    out, t = [], start
    for p in parts:
        d = (end - start) * len(p) / total
        out.append(Word(p, t, t + d))
        t += d
    return out


class ElevenLabsTTS:
    name = "elevenlabs"

    async def synthesize(self, text: str, language: str) -> Speech:
        s = get_settings()
        if not (s.elevenlabs_api_key and s.elevenlabs_voice_id):
            raise TTSError("ELEVENLABS_API_KEY / ELEVENLABS_VOICE_ID not set")
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{s.elevenlabs_voice_id}/with-timestamps"
        try:
            async with httpx.AsyncClient(timeout=120) as c:
                r = await c.post(url, params={"output_format": "mp3_44100_128"}, headers={"xi-api-key": s.elevenlabs_api_key},
                                 json={"text": text, "model_id": s.elevenlabs_model})
        except httpx.HTTPError as e:
            raise TTSError(f"tts network error {type(e).__name__}") from e
        if r.status_code != 200:
            raise TTSError(f"tts provider failed: HTTP {r.status_code}")
        data = r.json()
        al = data.get("alignment") or {}
        words = words_from_chars(al.get("characters", []), al.get("character_start_times_seconds", []), al.get("character_end_times_seconds", []))
        return Speech(base64.b64decode(data["audio_base64"]), "mp3", words)


class EdgeTTS:
    name = "edge"

    async def synthesize(self, text: str, language: str) -> Speech:
        try:
            import edge_tts
        except ImportError as e:
            raise TTSError("edge-tts is not installed (pip install edge-tts)") from e
        voice = get_settings().edge_tts_voice if language == "hi" else "en-IN-NeerjaNeural"
        audio, words = bytearray(), []
        try:
            async for ev in edge_tts.Communicate(text, voice, boundary="WordBoundary").stream():
                if ev["type"] == "audio":
                    audio += ev["data"]
                elif ev["type"] in ("WordBoundary", "SentenceBoundary"):
                    a = ev["offset"] / 1e7  # 100-nanosecond units
                    words += spread_words(ev["text"], a, a + ev["duration"] / 1e7)
        except Exception as e:  # noqa: BLE001  edge-tts raises several library-specific types
            raise TTSError(f"edge-tts failed: {type(e).__name__}") from e
        if not audio:
            raise TTSError("edge-tts returned no audio")
        return Speech(bytes(audio), "mp3", words)


class FakeTTS:
    """Offline stand-in: a soft tone as long as a real narration would be (0.4 s per word) with evenly spaced word timings."""

    name = "fake"

    def __init__(self, per_word: float = 0.4) -> None:
        self.per_word, self.calls = per_word, []

    async def synthesize(self, text: str, language: str) -> Speech:
        self.calls.append(text)
        parts = text.split()
        dur = max(0.8, len(parts) * self.per_word)
        rate, buf = 22050, io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"".join(struct.pack("<h", int(2500 * math.sin(2 * math.pi * 220 * i / rate))) for i in range(int(dur * rate))))
        return Speech(buf.getvalue(), "wav", [Word(p, i * self.per_word, (i + 1) * self.per_word - 0.05) for i, p in enumerate(parts)])


_provider: TTSProvider | None = None


def get_tts() -> TTSProvider:
    if _provider is not None:
        return _provider
    kind = get_settings().tts_provider
    if kind == "elevenlabs":
        return ElevenLabsTTS()
    if kind == "edge":
        return EdgeTTS()
    raise TTSError("TTS_PROVIDER is not configured (elevenlabs | edge)")


def set_tts(p: TTSProvider | None) -> None:
    global _provider
    _provider = p


def tts_ready() -> bool:
    s = get_settings()
    return _provider is not None or (s.tts_provider == "elevenlabs" and bool(s.elevenlabs_api_key and s.elevenlabs_voice_id)) or s.tts_provider == "edge"
