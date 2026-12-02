import uuid
from datetime import date, datetime

from sqlalchemy import (
    JSON, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models import BigIntPK, utcnow

CONTENT_TYPES = ("shayari", "quote", "joke", "muhavara", "paheli")
ITEM_STATUSES = ("published", "hidden")
PROMPT_KINDS = ("truth", "dare")


class SbCategory(Base):
    __tablename__ = "sb_categories"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # stable slug, e.g. love-shayari
    title: Mapped[str] = mapped_column(String(100))
    hindi_title: Mapped[str] = mapped_column(String(100))
    type: Mapped[str] = mapped_column(String(16), index=True)  # shayari|quote|joke|muhavara|paheli
    emoji: Mapped[str] = mapped_column(String(16))
    gradient: Mapped[list] = mapped_column(JSON)  # ["#RRGGBB", "#RRGGBB", ...]
    is_adult: Mapped[bool] = mapped_column(Boolean, default=False)
    is_devotional: Mapped[bool] = mapped_column(Boolean, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SbItem(Base):
    __tablename__ = "sb_items"
    __table_args__ = (
        Index("ix_sb_items_feed", "category_id", "status", "created_at"),
        Index("ix_sb_items_featured", "is_featured", "status", "featured_rank"),
    )

    pk: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # public id the app stores in favourites
    category_id: Mapped[str] = mapped_column(String(64), ForeignKey("sb_categories.id"))
    type: Mapped[str] = mapped_column(String(16))  # always the category's type
    text: Mapped[str] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(100), nullable=True)
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)  # muhavara meaning / paheli answer
    is_adult: Mapped[bool] = mapped_column(Boolean, default=False)
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False)
    featured_rank: Mapped[int] = mapped_column(Integer, default=0)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="published")  # published|hidden
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SbTruthDare(Base):
    __tablename__ = "sb_truth_dare"
    __table_args__ = (UniqueConstraint("kind", "text", name="uq_sb_truth_dare_kind_text"),)

    pk: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8))  # truth|dare
    text: Mapped[str] = mapped_column(String(300))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- accounts and coins ----

TXN_KINDS = ("welcome", "daily_bonus", "ad_reward", "bet", "love_calculator", "adult_unlock")
ROUND_RESULTS = ("win", "lose", "draw")


class SbUser(Base):
    """One ShayariBox account. `balance` always equals the sum of the user's sb_coin_txns."""

    __tablename__ = "sb_users"
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_sb_users_balance"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # A deleted account keeps only this empty row (no phone, name, age or passkey) to stop welcome-coin farming.
    phone: Mapped[str | None] = mapped_column(String(16), unique=True, nullable=True)  # +91XXXXXXXXXX
    name: Mapped[str] = mapped_column(String(40), default="")
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    passkey_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)  # salted + peppered scrypt
    signup_device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"), index=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    balance: Mapped[int] = mapped_column(Integer, default=0)
    streak: Mapped[int] = mapped_column(Integer, default=0)
    best_streak: Mapped[int] = mapped_column(Integer, default=0)
    played: Mapped[int] = mapped_column(Integer, default=0)
    won: Mapped[int] = mapped_column(Integer, default=0)
    lost: Mapped[int] = mapped_column(Integer, default=0)
    coins_won: Mapped[int] = mapped_column(Integer, default=0)
    coins_lost: Mapped[int] = mapped_column(Integer, default=0)
    last_bonus_on: Mapped[date | None] = mapped_column(Date, nullable=True)  # IST day

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SbSession(Base):
    """A logged-in user on one device. Only the SHA-256 of the token is stored."""

    __tablename__ = "sb_sessions"

    pk: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("sb_users.id"), index=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("devices.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SbGameRound(Base):
    """One bet: what was staked, picked and drawn, who won and when."""

    __tablename__ = "sb_game_rounds"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("sb_users.id"), index=True)
    game: Mapped[str] = mapped_column(String(24))
    bet: Mapped[int] = mapped_column(Integer)
    pick: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str] = mapped_column(String(16))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[str] = mapped_column(String(8))  # win|lose|draw
    delta: Mapped[int] = mapped_column(Integer)  # change in coins: +won / -lost / 0
    played_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SbCoinTxn(Base):
    """Coin ledger, append-only. `request_id` makes every change happen at most once."""

    __tablename__ = "sb_coin_txns"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_sb_coin_txns_request"),
        Index("ix_sb_coin_txns_history", "user_id", "pk"),
    )

    pk: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("sb_users.id"))
    request_id: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(24))  # TXN_KINDS
    amount: Mapped[int] = mapped_column(Integer)
    balance_after: Mapped[int] = mapped_column(Integer)
    round_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("sb_game_rounds.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SbAdReward(Base):
    """One rewarded-ad attempt. Google's signed callback turns it from pending to credited, once."""

    __tablename__ = "sb_ad_rewards"

    pk: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    nonce: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("sb_users.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|credited
    coins: Mapped[int] = mapped_column(Integer)
    transaction_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    ad_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    credited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
