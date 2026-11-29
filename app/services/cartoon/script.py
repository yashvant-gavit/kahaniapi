"""Story script: structured JSON with LOCKED character descriptions, validated, then turned into image prompts.

Consistency strategy (images are generated one by one, so nothing but the prompt links them):
  1. every character gets one fixed English `look` that is pasted verbatim into the prompt of every scene they appear in;
  2. the same STYLE and `setting` lines open every prompt;
  3. when the image provider supports reference images, a character sheet is generated first and passed with every scene.
"""
import logging
import re
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.services import moderation
from app.services import photos as photos_svc
from app.services.llm import get_llm

log = logging.getLogger(__name__)

CAMERAS = ("zoom_in", "zoom_out", "pan_left", "pan_right")
# Deliberately describes a look, never a brand ("Pixar"/"Disney" in a prompt asks for someone else's trademarked style).
STYLE = ("3D animated family-film style, soft cinematic lighting, glossy detailed render, big expressive eyes, warm vibrant colours, "
         "shallow depth of field, vertical 9:16 composition with the subject centred and room above and below, child-friendly, "
         "no text, no letters, no logos, no watermark")


class ScriptError(Exception):
    pass


@dataclass
class Character:
    id: str
    name: str
    look: str


@dataclass
class Scene:
    n: int
    narration: str
    action: str
    characters: list[str]
    camera: str


@dataclass
class Script:
    title: str
    setting: str
    characters: list[Character]
    scenes: list[Scene] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"title": self.title, "setting": self.setting,
                "characters": [c.__dict__ for c in self.characters], "scenes": [s.__dict__ for s in self.scenes]}

    @classmethod
    def from_json(cls, d: dict) -> "Script":
        return cls(d["title"], d["setting"], [Character(**c) for c in d["characters"]], [Scene(**s) for s in d["scenes"]])


def _words(t: str) -> int:
    return len(t.split())


def parse_script(raw: dict, *, min_scenes: int, max_scenes: int) -> Script:
    """Validate the LLM's JSON. Raises ScriptError with a message that is fed back to the model on the retry."""
    try:
        title, setting = str(raw["title"]).strip()[:80], str(raw["setting"]).strip()
        chars = [Character(str(c["id"]).strip(), str(c["name"]).strip()[:40], str(c["look"]).strip()) for c in raw["characters"]]
        scenes_raw = list(raw["scenes"])
    except (KeyError, TypeError, ValueError) as e:
        raise ScriptError(f"JSON is missing a required field: {e}") from e
    if not title or not setting:
        raise ScriptError("title/setting empty")
    if not 1 <= len(chars) <= 3:
        raise ScriptError("need 1 to 3 characters")
    ids = [c.id for c in chars]
    if len(set(ids)) != len(ids) or any(not re.fullmatch(r"c\d", i) for i in ids):
        raise ScriptError("character ids must be unique c1, c2, c3")
    for c in chars:
        if not c.name or _words(c.look) < 8:
            raise ScriptError(f"character {c.id} needs a name and a detailed look (colours, hair, outfit)")
    if not min_scenes <= len(scenes_raw) <= max_scenes:
        raise ScriptError(f"need between {min_scenes} and {max_scenes} scenes, got {len(scenes_raw)}")

    scenes: list[Scene] = []
    for i, s in enumerate(scenes_raw, start=1):
        try:
            narration, action = " ".join(str(s["narration"]).split()), " ".join(str(s["action"]).split())
            present = [str(x) for x in s.get("characters", [])]
        except (KeyError, TypeError, AttributeError) as e:
            raise ScriptError(f"scene {i} is missing narration/action") from e
        if not narration or not action:
            raise ScriptError(f"scene {i} narration/action empty")
        if _words(narration) > 40:
            raise ScriptError(f"scene {i} narration is too long ({_words(narration)} words, max 25)")
        present = [p for p in present if p in ids] or [ids[0]]
        cam = s.get("camera") if s.get("camera") in CAMERAS else CAMERAS[(i - 1) % 4]
        scenes.append(Scene(i, narration, action, present, cam))

    script = Script(title, setting, chars, scenes)
    # safety: kids' content only. Brands / known characters / violent or adult words in anything that reaches an image model.
    visual = " ".join([setting] + [c.look for c in chars] + [s.action for s in scenes])
    bad = photos_svc.blocked_reason(visual, allow_people=True)
    if bad:
        raise ScriptError(f"image descriptions contain a disallowed term ({bad}); use original characters and a gentle story")
    spoken = " ".join([title] + [s.narration for s in scenes] + [c.name for c in chars])
    if not moderation.check_output(spoken, "love").allowed or not moderation.check_input(spoken).allowed:
        raise ScriptError("narration is not suitable for children")
    return script


async def write_script(topic: str, language: str, scenes: int) -> Script:
    """LLM call + validation, one retry with the validation error as feedback."""
    s = get_settings()
    feedback = None
    for attempt in (1, 2):
        try:
            raw = await get_llm().cartoon_script(topic, language, scenes, feedback)
            return parse_script(raw, min_scenes=s.cartoon_scenes_min, max_scenes=s.cartoon_scenes_max)
        except (ScriptError, ValueError) as e:  # ValueError: LLM returned no JSON
            log.warning("cartoon script attempt %d rejected: %s", attempt, e)
            feedback = str(e)
    raise ScriptError(feedback or "script failed")


def _label(c: Character) -> str:
    return f"Character {c.id[1:]}"  # English labels in image prompts: a Devanagari name only confuses an image model


def _fill(script: Script, text: str) -> str:
    for c in script.characters:
        text = text.replace(f"[{c.id}]", _label(c))
    return text


def character_sheet_prompt(script: Script) -> str:
    chars = "\n".join(f"- {_label(c)}: {c.look}" for c in script.characters)
    return (f"{STYLE}.\nCharacter reference sheet: every character below shown once, full body, front view, neutral friendly pose, "
            f"standing side by side on a plain soft light background.\n{chars}")


def scene_prompt(script: Script, scene: Scene, *, with_reference: bool) -> str:
    present = [c for c in script.characters if c.id in scene.characters]
    chars = "\n".join(f"- {_label(c)}: {c.look}" for c in present)
    ref = "Use the attached reference image: the characters must look EXACTLY the same (face, hair, outfit colours).\n" if with_reference else ""
    return (f"{STYLE}.\nSetting: {script.setting}\nCharacters in this scene (identical in every scene of the story):\n{chars}\n"
            f"{ref}Scene: {_fill(script, scene.action)}")
