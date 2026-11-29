"""photos table + photo background columns on videos

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-29 10:05:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: Union[str, Sequence[str], None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "photos",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("provider_id", sa.String(length=32), nullable=False),
        sa.Column("theme", sa.String(length=24), nullable=False),
        sa.Column("query", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("file_name", sa.String(length=128), nullable=False),
        sa.Column("source_url", sa.String(length=500), nullable=False),
        sa.Column("creator_name", sa.String(length=120), nullable=False),
        sa.Column("creator_url", sa.String(length=500), nullable=False),
        sa.Column("description", sa.String(length=300), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("used_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "provider_id", name="uq_photos_provider_id"),
    )
    op.create_index("ix_photos_theme", "photos", ["theme", "status"], unique=False)
    with op.batch_alter_table("videos") as b:
        b.add_column(sa.Column("photo_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("credit", sa.String(length=200), nullable=True))
        b.add_column(sa.Column("credit_url", sa.String(length=500), nullable=True))
        b.create_foreign_key("fk_videos_photo_id", "photos", ["photo_id"], ["id"])


def downgrade() -> None:
    with op.batch_alter_table("videos") as b:
        b.drop_constraint("fk_videos_photo_id", type_="foreignkey")
        b.drop_column("credit_url")
        b.drop_column("credit")
        b.drop_column("photo_id")
    op.drop_index("ix_photos_theme", table_name="photos")
    op.drop_table("photos")
