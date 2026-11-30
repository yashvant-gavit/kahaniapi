from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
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
