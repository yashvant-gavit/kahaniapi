"""ShayariBox tables (sb_*): categories, items, truth/dare prompts

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-30 12:00:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: Union[str, Sequence[str], None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sb_categories",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("title", sa.String(100), nullable=False),
        sa.Column("hindi_title", sa.String(100), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("emoji", sa.String(16), nullable=False),
        sa.Column("gradient", sa.JSON(), nullable=False),
        sa.Column("is_adult", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_devotional", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sb_categories_type", "sb_categories", ["type"])

    op.create_table(
        "sb_items",
        sa.Column("pk", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True),
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("category_id", sa.String(64), sa.ForeignKey("sb_categories.id"), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("author", sa.String(100), nullable=True),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("is_adult", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_featured", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("featured_rank", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("likes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="published"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sb_items_id", "sb_items", ["id"], unique=True)
    op.create_index("ix_sb_items_feed", "sb_items", ["category_id", "status", "created_at"])
    op.create_index("ix_sb_items_featured", "sb_items", ["is_featured", "status", "featured_rank"])

    op.create_table(
        "sb_truth_dare",
        sa.Column("pk", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("text", sa.String(300), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("kind", "text", name="uq_sb_truth_dare_kind_text"),
    )


def downgrade() -> None:
    op.drop_table("sb_truth_dare")
    op.drop_index("ix_sb_items_featured", table_name="sb_items")
    op.drop_index("ix_sb_items_feed", table_name="sb_items")
    op.drop_index("ix_sb_items_id", table_name="sb_items")
    op.drop_table("sb_items")
    op.drop_index("ix_sb_categories_type", table_name="sb_categories")
    op.drop_table("sb_categories")
