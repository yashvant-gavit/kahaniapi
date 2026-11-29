"""Image providers. One method: prompt (+ optional reference images) -> image bytes.

Both real providers are called through plain HTTPS (httpx). Model names, sizes and aspect ratios come from settings because
vendors rename models often; check the vendor docs when you set them. API keys are never logged.
"""
import asyncio
import base64
import hashlib
import io
import logging
import random
from typing import Protocol

import httpx
from PIL import Image, ImageDraw, ImageFilter

from app.core.config import get_settings

log = logging.getLogger(__name__)
RETRY_DELAYS = (2.0, 6.0)  # seconds before retry 1 and 2 (tests set this to ())


class ImageError(Exception):
    pass


class ImageProvider(Protocol):
    name: str
    supports_reference: bool

    async def generate(self, prompt: str, references: list[bytes] | None = None, aspect: str | None = None) -> bytes: ...


async def _post_json(url: str, *, headers: dict, body: dict, timeout: float = 180) -> dict:
    """POST with retry on 429/5xx/network errors. Raises ImageError without leaking the key or the prompt."""
    last = ""
    for delay in (0.0, *RETRY_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(url, headers=headers, json=body)
        except httpx.HTTPError as e:
            last = f"network error {type(e).__name__}"
            continue
        if r.status_code == 200:
            return r.json()
        last = f"HTTP {r.status_code}"
        if r.status_code not in (429, 500, 502, 503, 504):
            break  # 400/401/403 (bad key, blocked prompt, bad model name): retrying will not help
    raise ImageError(f"image provider failed: {last}")


class GeminiImages:
    """Google Gemini image models via the Interactions API (supports reference images -> better character consistency)."""

    name, supports_reference = "gemini", True

    async def generate(self, prompt: str, references: list[bytes] | None = None, aspect: str | None = None) -> bytes:
        s = get_settings()
        if not s.gemini_api_key:
            raise ImageError("GEMINI_API_KEY not set")
        blocks: list[dict] = [{"type": "text", "text": prompt}]
        blocks += [{"type": "image", "mime_type": "image/png", "data": base64.b64encode(r).decode()} for r in (references or [])]
        body = {"model": s.gemini_image_model, "input": blocks,
                "response_format": {"type": "image", "mime_type": "image/jpeg", "aspect_ratio": aspect or s.gemini_image_aspect, "image_size": s.gemini_image_size}}
        data = await _post_json("https://generativelanguage.googleapis.com/v1beta/interactions",
                                headers={"x-goog-api-key": s.gemini_api_key, "Content-Type": "application/json"}, body=body)
        b64 = (data.get("output_image") or {}).get("data")
        if not b64:  # interleaved shape: steps[].content[] blocks of type image
            for step in data.get("steps", []):
                for blk in step.get("content", []) if step.get("type") == "model_output" else []:
                    if blk.get("type") == "image" and blk.get("data"):
                        b64 = blk["data"]
                        break
        if not b64:
            raise ImageError("image provider returned no image (prompt may have been blocked)")
        return base64.b64decode(b64)


class OpenAIImages:
    """OpenAI GPT image models (text prompt only here: reference images are not used, consistency relies on the locked descriptions)."""

    name, supports_reference = "openai", False

    async def generate(self, prompt: str, references: list[bytes] | None = None, aspect: str | None = None) -> bytes:
        s = get_settings()
        if not s.openai_api_key:
            raise ImageError("OPENAI_API_KEY not set")
        data = await _post_json("https://api.openai.com/v1/images/generations",
                                headers={"Authorization": f"Bearer {s.openai_api_key}"},
                                body={"model": s.openai_image_model, "prompt": prompt, "size": s.openai_image_size, "n": 1})
        try:
            return base64.b64decode(data["data"][0]["b64_json"])
        except (KeyError, IndexError, TypeError) as e:
            raise ImageError("image provider returned no image") from e


class FakeImages:
    """Offline stand-in: a deterministic, colourful 9:16 'cartoon-ish' picture per prompt. Lets the whole pipeline run without keys."""

    name, supports_reference = "fake", True

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []  # (prompt, number of reference images)
        self.aspects: list[str | None] = []
        self.references: list[list[bytes]] = []

    async def generate(self, prompt: str, references: list[bytes] | None = None, aspect: str | None = None) -> bytes:
        self.calls.append((prompt, len(references or [])))
        self.aspects.append(aspect)
        self.references.append(list(references or []))
        rnd = random.Random(int(hashlib.md5(prompt.encode()).hexdigest()[:8], 16))
        w, h = 864, 1536
        img = Image.linear_gradient("L").resize((w, h)).convert("RGB")
        sky = tuple(rnd.randint(120, 230) for _ in range(3))
        img = Image.blend(img, Image.new("RGB", (w, h), sky), 0.75)
        d = ImageDraw.Draw(img)
        d.rectangle((0, int(h * 0.68), w, h), fill=(90, 170, 80))
        d.ellipse((w * 0.62, h * 0.08, w * 0.62 + 170, h * 0.08 + 170), fill=(255, 240, 170))
        for i, x in enumerate((0.30, 0.70)):  # two simple 'characters'
            cx, cy = int(w * x), int(h * 0.52)
            col = (230, 190, 60) if i == 0 else (220, 60, 60)
            d.rounded_rectangle((cx - 90, cy, cx + 90, cy + 250), 40, fill=col)
            d.ellipse((cx - 85, cy - 170, cx + 85, cy), fill=(245, 205, 170))
            d.ellipse((cx - 40, cy - 100, cx - 20, cy - 80), fill=(40, 30, 30))
            d.ellipse((cx + 20, cy - 100, cx + 40, cy - 80), fill=(40, 30, 30))
        buf = io.BytesIO()
        img.filter(ImageFilter.GaussianBlur(1)).save(buf, "PNG")
        return buf.getvalue()


_provider: ImageProvider | None = None


def get_image_provider() -> ImageProvider:
    if _provider is not None:
        return _provider
    kind = get_settings().image_provider
    if kind == "gemini":
        return GeminiImages()
    if kind == "openai":
        return OpenAIImages()
    raise ImageError("IMAGE_PROVIDER is not configured (gemini | openai)")


def set_image_provider(p: ImageProvider | None) -> None:
    global _provider
    _provider = p


def image_ready() -> bool:
    s = get_settings()
    return _provider is not None or (s.image_provider == "gemini" and bool(s.gemini_api_key)) or (s.image_provider == "openai" and bool(s.openai_api_key))
