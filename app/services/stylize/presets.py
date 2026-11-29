"""Style presets. The keys are what the app sends; the prompts describe the LOOK in generic words and never name a studio, film or
brand (no trademarks in prompts). Edit the descriptions to tune the look."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Style:
    key: str
    label_en: str
    label_hi: str
    look: str


STYLES: dict[str, Style] = {s.key: s for s in (
    Style("3d_pixar", "3D animated movie", "3D एनिमेटेड फ़िल्म",
          "a polished 3D animated family-film character: smooth soft skin shading, large expressive eyes, gently rounded stylised proportions, "
          "rich saturated colours and warm cinematic lighting with soft depth of field"),
    Style("anime_ghibli", "Hand-painted anime", "हाथ से बनी एनिमे पेंटिंग",
          "a hand-painted 2D anime film frame: clean thin line art, flat soft colours with watercolour-style painted backgrounds, "
          "gentle natural palette, tender expressions and lots of atmosphere"),
    Style("comic_art", "Comic book", "कॉमिक बुक",
          "a bold comic-book illustration: thick black ink outlines, halftone dot shading, flat saturated colours, dramatic highlights"),
    Style("clay_3d", "Clay 3D", "क्ले 3D",
          "a handmade claymation figure: modelling-clay texture with tiny fingerprint marks, slightly lumpy rounded shapes, "
          "soft studio lighting and a miniature-set look"),
)}
MAX_CUSTOM = 200


def get_style(key: str) -> Style | None:
    return STYLES.get(key)


def build_prompt(style: Style, custom: str | None, *, anchored: bool = False) -> str:
    """`anchored` = a second attached image shows the already finished first frame of the same clip (keeps a video consistent)."""
    parts = [
        f"Redraw the attached photograph as {style.look}.",
        "Keep the same person or people and the same subject: the same face shape and features, hairstyle, skin tone, expression, clothing, pose, "
        "and keep the same composition and background layout. The result must still be clearly recognisable as the person in the photo.",
        "Do not add text, captions, watermarks, logos or extra people. Keep it wholesome and suitable for all ages, with no nudity.",
    ]
    if anchored:
        parts.append("The second attached image is the finished cartoon version of an earlier frame of the same clip. Match its colours, line quality, "
                     "shading and character design exactly, but follow the pose and content of the first attached photo.")
    if custom:
        parts.append(f"Extra style notes from the user: {custom}")
    return " ".join(parts)
