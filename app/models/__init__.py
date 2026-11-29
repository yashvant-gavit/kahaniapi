import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

# BigInteger PK must be plain INTEGER on SQLite (tests) to autoincrement.
BigIntPK = BigInteger().with_variant(Integer, "sqlite")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    device_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    fcm_token: Mapped[str | None] = mapped_column(String(512), nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    notifications_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # extra generations earned (e.g. rewarded ads, later)
    bonus_credits: Mapped[int] = mapped_column(Integer, default=0)
    streak_count: Mapped[int] = mapped_column(Integer, default=0)
    longest_streak: Mapped[int] = mapped_column(Integer, default=0)
    last_active_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Series(Base):
    """A multi-episode kahani. `bible` keeps characters/setting/outline so every episode stays consistent."""

    __tablename__ = "series"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200))
    synopsis: Mapped[str] = mapped_column(Text)
    mood: Mapped[str] = mapped_column(String(16), index=True)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|completed|paused
    total_episodes: Mapped[int] = mapped_column(Integer)
    generated_count: Mapped[int] = mapped_column(Integer, default=0)  # episodes created so far
    cadence_days: Mapped[int] = mapped_column(Integer, default=1)
    next_episode_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    bible: Mapped[dict] = mapped_column(JSON)
    followers: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SeriesFollow(Base):
    __tablename__ = "series_follows"
    __table_args__ = (UniqueConstraint("device_id", "series_id"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    series_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("series.id"), index=True)
    last_read_episode: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Content(Base):
    __tablename__ = "contents"
    __table_args__ = (
        Index("ix_contents_feed", "status", "mood", "score"),
        Index("ix_contents_daily", "daily_date", "mood"),
        UniqueConstraint("series_id", "episode_no", name="uq_contents_series_episode"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    type: Mapped[str] = mapped_column(String(16), default="shayari")  # shayari|quote|kahani|video
    mood: Mapped[str] = mapped_column(String(16), index=True)  # romantic|sad|god|love
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    body: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(8), default="hi")
    # ai_daily = public feed content; user_generated = private, only owner sees
    source: Mapped[str] = mapped_column(String(16), default="ai_daily")
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|published|rejected|private
    owner_device_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("devices.id"), nullable=True, index=True
    )
    body_hash: Mapped[str] = mapped_column(String(64), unique=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # moderation info, prompt version...
    daily_date: Mapped[date | None] = mapped_column(Date, nullable=True)  # release date (episodes too)
    series_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("series.id"), nullable=True, index=True)
    episode_no: Mapped[int | None] = mapped_column(Integer, nullable=True)

    views: Mapped[int] = mapped_column(Integer, default=0)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    shares: Mapped[int] = mapped_column(Integer, default=0)
    copies: Mapped[int] = mapped_column(Integer, default=0)
    read_ms_total: Mapped[int] = mapped_column(BigInteger, default=0)
    score: Mapped[float] = mapped_column(Float, default=0.0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_device_content", "device_id", "content_id"),
        Index("ix_events_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    content_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("contents.id"))
    type: Mapped[str] = mapped_column(String(16))  # view|like|unlike|share|copy|read
    value: Mapped[int] = mapped_column(Integer, default=0)  # read_ms for "read"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Favourite(Base):
    __tablename__ = "favourites"
    __table_args__ = (UniqueConstraint("device_id", "content_id"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    content_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("contents.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Like(Base):
    """One like per device per content (idempotent), so counters can't be inflated."""

    __tablename__ = "likes"
    __table_args__ = (UniqueConstraint("device_id", "content_id"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    content_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("contents.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdReward(Base):
    """One rewarded-ad attempt. Row is created (pending) when the app asks to show an ad; the nonce goes to AdMob
    as custom_data. The signed SSV callback flips it to credited, exactly once."""

    __tablename__ = "ad_rewards"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    nonce: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|credited
    purpose: Mapped[str] = mapped_column(String(16), default="credit")  # credit (bonus_credits) | unlock (one episode)
    content_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("contents.id"), nullable=True)
    transaction_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    ad_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credits: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    credited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Entitlement(Base):
    """Ad-free premium bought via Google Play. One purchase token belongs to one device at a time."""

    __tablename__ = "entitlements"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    product_id: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))  # subscription | lifetime
    purchase_token: Mapped[str] = mapped_column(String(512), unique=True)
    state: Mapped[str] = mapped_column(String(48), default="")  # raw Google state, for debugging
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    access_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # None = lifetime
    auto_renewing: Mapped[bool] = mapped_column(Boolean, default=False)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    test_purchase: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EpisodeUnlock(Base):
    __tablename__ = "episode_unlocks"
    __table_args__ = (UniqueConstraint("device_id", "content_id"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    content_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("contents.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdEvent(Base):
    """Client-reported ad analytics (impression/click/failed/paid) so you can see ad performance per placement."""

    __tablename__ = "ad_events"
    __table_args__ = (Index("ix_ad_events_created", "created_at"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    placement: Mapped[str] = mapped_column(String(32))  # feed | reader | rewarded_credit | rewarded_unlock
    ad_format: Mapped[str] = mapped_column(String(16))  # native | rewarded
    action: Mapped[str] = mapped_column(String(16))  # impression | click | failed | paid
    value_micros: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # AdMob onPaidEvent valueMicros
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Video(Base):
    """A rendered video status (.mp4) for one shayari/quote in one style."""

    __tablename__ = "videos"
    __table_args__ = (Index("ix_videos_lookup", "device_id", "content_id", "style", "watermark"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    content_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("contents.id"))
    style: Mapped[str] = mapped_column(String(32))
    watermark: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|rendering|ready|failed
    file_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    duration_s: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    photo_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("photos.id", name="fk_videos_photo_id"), nullable=True)
    credit: Mapped[str | None] = mapped_column(String(200), nullable=True)  # snapshot: "Photo: <name> / Pexels"
    credit_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Photo(Base):
    """A stock photo/illustration downloaded to our own server (Pixabay forbids hotlinking), with its provenance."""

    __tablename__ = "photos"
    __table_args__ = (UniqueConstraint("provider", "provider_id", name="uq_photos_provider_id"), Index("ix_photos_theme", "theme", "status"))

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(16))  # pexels | pixabay
    provider_id: Mapped[str] = mapped_column(String(32))
    theme: Mapped[str] = mapped_column(String(24))  # romantic | sad | god | love | cartoon
    query: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(16), default="photo")  # photo | illustration
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    file_name: Mapped[str] = mapped_column(String(128))
    source_url: Mapped[str] = mapped_column(String(500))  # the photo's page on the provider
    creator_name: Mapped[str] = mapped_column(String(120), default="")
    creator_url: Mapped[str] = mapped_column(String(500), default="")
    description: Mapped[str] = mapped_column(String(300), default="")  # alt text / tags from the provider
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | rejected
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NewsCard(Base):
    """A finished news image card: short headline over a stock photo. One per (article, format)."""

    __tablename__ = "news_cards"
    __table_args__ = (UniqueConstraint("url_hash", "fmt", name="uq_news_cards_article_fmt"), Index("ix_news_cards_created", "created_at"))

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    url_hash: Mapped[str] = mapped_column(String(40))  # sha1 of the article URL
    fmt: Mapped[str] = mapped_column(String(12))  # portrait | square | story
    category: Mapped[str] = mapped_column(String(16))
    headline: Mapped[str] = mapped_column(String(200))  # our own short rewrite, shown on the card
    summary: Mapped[str] = mapped_column(String(300))
    source_name: Mapped[str] = mapped_column(String(120))
    source_url: Mapped[str] = mapped_column(String(500))  # the original article
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    photo_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("photos.id", name="fk_news_cards_photo_id"), nullable=True)
    credit: Mapped[str | None] = mapped_column(String(200), nullable=True)
    credit_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_name: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CartoonVideo(Base):
    """One AI 3D-cartoon story video job. `stage`/`progress` are what the status endpoint shows while it runs."""

    __tablename__ = "cartoon_videos"
    __table_args__ = (Index("ix_cartoon_videos_device", "device_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    topic: Mapped[str] = mapped_column(String(300))
    language: Mapped[str] = mapped_column(String(8), default="hi")
    scenes_requested: Mapped[int] = mapped_column(Integer, default=5)
    animation: Mapped[str] = mapped_column(String(12), default="kenburns")
    music: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(12), default="queued")  # queued | running | ready | failed | expired
    stage: Mapped[str] = mapped_column(String(16), default="queued")  # queued|script|images|voice|render|done
    progress: Mapped[int] = mapped_column(Integer, default=0)  # 0..100
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    script: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # locked characters + scenes (narration, prompts, camera)
    file_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    thumb_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StylizeJob(Base):
    """One photo/video -> cartoon restyling job. Files are private (served only through the owner's authenticated endpoints)."""

    __tablename__ = "stylize_jobs"
    __table_args__ = (Index("ix_stylize_jobs_device", "device_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    kind: Mapped[str] = mapped_column(String(8))  # image | video
    style: Mapped[str] = mapped_column(String(24))
    custom_prompt: Mapped[str | None] = mapped_column(String(200), nullable=True)
    animate: Mapped[bool] = mapped_column(Boolean, default=False)  # image only: also make a short silent animated MP4
    status: Mapped[str] = mapped_column(String(12), default="queued")  # queued | running | ready | failed | expired
    stage: Mapped[str] = mapped_column(String(16), default="queued")  # queued|prepare|stylize|animate|encode|done
    progress: Mapped[int] = mapped_column(Integer, default=0)
    input_name: Mapped[str] = mapped_column(String(64))  # <id>.jpg|png|webp|mp4|mov in media/stylize_in
    width: Mapped[int] = mapped_column(Integer, default=0)  # of the original
    height: Mapped[int] = mapped_column(Integer, default=0)
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)  # of the original video
    result_name: Mapped[str | None] = mapped_column(String(64), nullable=True)  # the .png (image job) or .mp4 (video job)
    animation_name: Mapped[str | None] = mapped_column(String(64), nullable=True)  # the optional .mp4 of an image job
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    frames_done: Mapped[int] = mapped_column(Integer, default=0)
    frames_total: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Generation(Base):
    """One row per user-input generation (naam shayari / meri baat). Used for quota + audit."""

    __tablename__ = "generations"
    __table_args__ = (Index("ix_generations_device_day", "device_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    kind: Mapped[str] = mapped_column(String(16))  # name_shayari|my_words
    input_text: Mapped[str] = mapped_column(Text)
    mood: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str] = mapped_column(String(16))  # ok|blocked_input|blocked_output|support
    content_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("contents.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
