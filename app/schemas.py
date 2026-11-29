import re
import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Mood = Literal["romantic", "sad", "god", "love"]
EventType = Literal["view", "like", "unlike", "share", "copy", "read"]

_NAME_RE = re.compile(r"^[A-Za-zऀ-ॿ][A-Za-zऀ-ॿ .'\-]{0,29}$")


class RegisterIn(BaseModel):
    device_id: str = Field(min_length=8, max_length=128)
    fcm_token: str | None = Field(default=None, max_length=512)
    timezone: str = "Asia/Kolkata"


class DeviceOut(BaseModel):
    token: str | None = None
    streak_count: int
    longest_streak: int
    notifications_enabled: bool
    timezone: str


class DevicePatch(BaseModel):
    fcm_token: str | None = Field(default=None, max_length=512)
    notifications_enabled: bool | None = None
    timezone: str | None = None


class CheckinOut(BaseModel):
    streak_count: int
    longest_streak: int
    first_today: bool


class ContentOut(BaseModel):
    id: uuid.UUID
    type: str
    mood: str
    title: str | None
    body: str
    likes: int
    shares: int
    liked: bool = False
    saved: bool = False
    series_id: uuid.UUID | None = None
    episode_no: int | None = None
    locked: bool = False  # true => body is empty until the episode is unlocked (rewarded ad) or the user is premium
    created_at: datetime


class FeedOut(BaseModel):
    items: list[ContentOut]
    next_cursor: str | None
    # Native ad positions on THIS page: render an ad immediately BEFORE items[i] for every i listed.
    # Empty for premium users or when ads are off. Positions are computed from the absolute feed index,
    # so they stay consistent across pages.
    ad_slots: list[int] = []


class DailyOut(BaseModel):
    date: date
    items: list[ContentOut]


class EventIn(BaseModel):
    content_id: uuid.UUID
    type: EventType
    value: int = Field(default=0, ge=0, le=3_600_000)  # read time in ms for "read"


class EventsIn(BaseModel):
    events: list[EventIn] = Field(max_length=100)


class EventsOut(BaseModel):
    accepted: int


class NameShayariIn(BaseModel):
    name: str
    mood: Mood = "romantic"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not _NAME_RE.match(v):
            raise ValueError("नाम 1-30 अक्षरों का होना चाहिए (हिंदी/अंग्रेज़ी अक्षर)")
        return v


class MyWordsIn(BaseModel):
    text: str = Field(min_length=5, max_length=300)
    mood: Mood = "romantic"

    @field_validator("text")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 5:
            raise ValueError("थोड़ा और लिखिए")
        return v


class QuotaOut(BaseModel):
    premium: bool = False
    free_per_day: int
    free_left: int
    story_free_per_day: int
    story_free_left: int
    video_free_per_day: int
    video_free_left: int
    cartoon_free_per_day: int = 0
    cartoon_free_left: int = 0
    bonus_credits: int
    can_generate: bool
    can_generate_story: bool
    can_generate_video: bool
    can_generate_cartoon: bool = False
    stylize_free_per_day: int = 0
    stylize_free_left: int = 0
    can_stylize: bool = False
    stylize_video_free_per_day: int = 0
    stylize_video_free_left: int = 0
    can_stylize_video: bool = False


class StoryIn(BaseModel):
    idea: str = Field(min_length=5, max_length=300)
    mood: Mood = "love"

    @field_validator("idea")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 5:
            raise ValueError("थोड़ा और लिखिए")
        return v


class SeriesOut(BaseModel):
    id: uuid.UUID
    title: str
    synopsis: str
    mood: str
    total_episodes: int
    released: int  # episodes the reader can open today
    is_complete: bool
    followers: int
    following: bool = False
    last_read_episode: int = 0
    characters: list[dict] | None = None  # only in detail view


class EpisodeBrief(BaseModel):
    id: uuid.UUID
    episode_no: int
    title: str | None
    summary: str | None
    read: bool = False
    locked: bool = False


class ProgressIn(BaseModel):
    episode_no: int = Field(ge=1, le=100)


class AdminSeriesIn(BaseModel):
    mood: Mood
    theme: str | None = Field(default=None, max_length=200)
    total_episodes: int | None = Field(default=None, ge=2, le=30)
    release_date: date | None = None  # date of episode 1 (default: today IST)


class GenerateOut(BaseModel):
    status: Literal["ok", "blocked", "support"]
    message: str | None = None
    content: ContentOut | None = None
    quota: QuotaOut


class AdminStatusIn(BaseModel):
    status: Literal["published", "rejected", "draft"]


AdPlacement = Literal["feed", "reader", "rewarded_credit", "rewarded_unlock"]
AdAction = Literal["impression", "click", "failed", "paid"]


class AdEventIn(BaseModel):
    placement: AdPlacement
    format: Literal["native", "rewarded"] = "native"
    action: AdAction
    value_micros: int | None = Field(default=None, ge=0, le=10**12)  # AdMob onPaidEvent valueMicros (action="paid")
    currency: str | None = Field(default=None, max_length=8)


class AdEventsIn(BaseModel):
    events: list[AdEventIn] = Field(max_length=100)
