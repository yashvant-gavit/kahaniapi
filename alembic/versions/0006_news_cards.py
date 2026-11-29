"""news cards

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29 11:00:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "news_cards",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("url_hash", sa.String(length=40), nullable=False),
        sa.Column("fmt", sa.String(length=12), nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("headline", sa.String(length=200), nullable=False),
        sa.Column("summary", sa.String(length=300), nullable=False),
        sa.Column("source_name", sa.String(length=120), nullable=False),
        sa.Column("source_url", sa.String(length=500), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("photo_id", sa.Uuid(), nullable=True),
        sa.Column("credit", sa.String(length=200), nullable=True),
        sa.Column("credit_url", sa.String(length=500), nullable=True),
        sa.Column("file_name", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["photo_id"], ["photos.id"], name="fk_news_cards_photo_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("url_hash", "fmt", name="uq_news_cards_article_fmt"),
    )
    op.create_index("ix_news_cards_created", "news_cards", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_news_cards_created", table_name="news_cards")
    op.drop_table("news_cards")
