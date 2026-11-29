"""Rule-based moderation for user input and generated output.

This is the first (cheap, deterministic) layer. The LLM prompts add a second layer
(they are told to refuse unsafe requests). Extend the lists below as you see real traffic.
"""
import re
from dataclasses import dataclass

HELPLINE_TEXT = (
    "आप जो महसूस कर रहे हैं, वो बहुत भारी होगा, और आप अकेले नहीं हैं। "
    "किसी अपने से बात कीजिए, या अभी Tele-MANAS हेल्पलाइन 14416 पर कॉल कीजिए "
    "(मुफ़्त, 24x7, कई भाषाओं में)। अगर जान को ख़तरा है तो 112 पर कॉल करें।"
)

# Self-harm: Devanagari, Roman Hinglish, English. Kept as phrases, not single words,
# so that normal sad poetry ("दिल टूट गया") is not blocked.
_SELF_HARM = [
    r"आत्महत्या", r"ख़?ुदकुशी", r"सुसाइड", r"मरना\s*चाह", r"मरने\s*का\s*मन", r"मरने\s*की\s*इच्छा", r"मर\s*जाने\s*का\s*मन", r"मर\s*जाने\s*की\s*इच्छा",
    r"जीने\s*का\s*मन\s*नहीं", r"जीने\s*की\s*इच्छा\s*नहीं", r"जीना\s*नहीं\s*चाह", r"ज़िंदगी\s*से\s*तंग",
    r"जिंदगी\s*से\s*तंग", r"फांसी\s*लगा", r"फाँसी\s*लगा", r"नस\s*काट", r"जहर\s*खा", r"ज़हर\s*खा",
    r"sucide", r"jaan\s*dena\s*chahta", r"marne\s*ka\s*mann", r"jeene\s*ka\s*mann\s*nahi", r"खुद\s*को\s*(मार|ख़त्म|खत्म)", r"मर\s*जाना\s*चाह",
    r"मर\s*जाऊं", r"मर\s*जाऊँ", r"जान\s*दे\s*दू", r"जान\s*दे\s*दूं", r"जीना\s*नहीं\s*चाह",
    r"जिंदगी\s*खत्म\s*कर", r"ज़िंदगी\s*ख़त्म\s*कर",
    r"suicide", r"kill\s*myself", r"end\s*my\s*life", r"want\s*to\s*die",
    r"marna\s*chahta", r"marna\s*chahti", r"mar\s*jana\s*chahta", r"mar\s*jana\s*chahti",
    r"khudkushi", r"atmahatya", r"jaan\s*de\s*dunga", r"jaan\s*de\s*dungi",
    r"jeena\s*nahi\s*chahta", r"jeena\s*nahi\s*chahti", r"zindagi\s*khatam\s*kar",
]

# Abuse / sexual / hate. Intentionally small; grow it from real data.
_ABUSE = [
    r"मादरचोद", r"बहनचोद", r"भोसड़ी", r"रंडी", r"हरामी", r"कमीना", r"चूतिया", r"गांडू",
    r"madarchod", r"behenchod", r"bhosdi", r"randi", r"harami", r"chutiya", r"gandu", r"\bbc\b", r"\bmc\b",
    r"fuck", r"bitch", r"slut", r"bastard",
]
_SEXUAL = [r"सेक्स", r"नंगी", r"नंगा", r"अश्लील", r"\bsex\b", r"nude", r"nangi", r"porn"]
_VIOLENCE = [r"जान\s*से\s*मार", r"क़त्ल", r"कत्ल", r"जला\s*दू", r"jaan\s*se\s*mar", r"\bkill\b", r"qatl"]
# Things a generated *sad* piece must never glorify
_GLORIFY = _SELF_HARM + [r"मौत\s*ही\s*रास्ता", r"मर\s*जाना\s*बेहतर"]

_ZW = dict.fromkeys(map(ord, "​‌‍﻿"), None)


def _norm(text: str) -> str:
    return text.translate(_ZW).lower()


def _compile(patterns: list[str]) -> re.Pattern:
    return re.compile("|".join(patterns), re.IGNORECASE)


_RE = {
    "self_harm": _compile(_SELF_HARM),
    "abuse": _compile(_ABUSE),
    "sexual": _compile(_SEXUAL),
    "violence": _compile(_VIOLENCE),
}
_RE_GLORIFY = _compile(_GLORIFY)


@dataclass
class ModerationResult:
    allowed: bool
    category: str | None = None  # self_harm|abuse|sexual|violence
    message: str | None = None  # user-facing text (Hindi)


def check_input(text: str) -> ModerationResult:
    t = _norm(text)
    if _RE["self_harm"].search(t):
        return ModerationResult(False, "self_harm", HELPLINE_TEXT)
    for cat, msg in (
        ("abuse", "इस तरह के शब्दों से शायरी नहीं बन सकती। कृपया सम्मानजनक शब्द लिखें।"),
        ("sexual", "ये विषय हमारे ऐप में उपलब्ध नहीं है। कुछ और लिखकर देखें।"),
        ("violence", "हिंसा वाले विषय पर शायरी नहीं बन सकती। कुछ और लिखकर देखें।"),
    ):
        if _RE[cat].search(t):
            return ModerationResult(False, cat, msg)
    return ModerationResult(True)


def check_output(text: str, mood: str | None = None, allow_violence: bool = False) -> ModerationResult:
    """allow_violence=True for long stories (e.g. a battle in a mythological tale); abuse/sexual/self-harm stay blocked."""
    t = _norm(text)
    for cat in ("abuse", "sexual") + (() if allow_violence else ("violence",)):
        if _RE[cat].search(t):
            return ModerationResult(False, cat)
    if _RE_GLORIFY.search(t):
        return ModerationResult(False, "self_harm")
    return ModerationResult(True)
