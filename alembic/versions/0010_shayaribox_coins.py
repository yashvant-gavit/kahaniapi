"""ShayariBox accounts and coins (sb_users, sb_sessions, sb_game_rounds, sb_coin_txns, sb_ad_rewards)

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-01 12:00:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: Union[str, Sequence[str], None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _pk() -> sa.Column:
    return sa.Column("pk", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True)


def _count(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer(), nullable=False, server_default="0")


def upgrade() -> None:
    op.create_table(
        "sb_users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("phone", sa.String(16), nullable=True, unique=True),
        sa.Column("name", sa.String(40), nullable=False, server_default=""),
        sa.Column("age", sa.Integer(), nullable=True),
        sa.Column("passkey_hash", sa.String(255), nullable=True),
        sa.Column("signup_device_id", sa.Uuid(), sa.ForeignKey("devices.id"), nullable=False),
        _count("failed_attempts"),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        _count("balance"), _count("streak"), _count("best_streak"), _count("played"), _count("won"), _count("lost"),
        _count("coins_won"), _count("coins_lost"),
        sa.Column("last_bonus_on", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("balance >= 0", name="ck_sb_users_balance"),
    )
    op.create_index("ix_sb_users_signup_device_id", "sb_users", ["signup_device_id"])

    op.create_table(
        "sb_sessions",
        _pk(),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("sb_users.id"), nullable=False),
        sa.Column("device_id", sa.Uuid(), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sb_sessions_user_id", "sb_sessions", ["user_id"])

    op.create_table(
        "sb_game_rounds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("sb_users.id"), nullable=False),
        sa.Column("game", sa.String(24), nullable=False),
        sa.Column("bet", sa.Integer(), nullable=False),
        sa.Column("pick", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("result", sa.String(8), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("played_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sb_game_rounds_user_id", "sb_game_rounds", ["user_id"])

    op.create_table(
        "sb_coin_txns",
        _pk(),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("sb_users.id"), nullable=False),
        sa.Column("request_id", sa.String(80), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("balance_after", sa.Integer(), nullable=False),
        sa.Column("round_id", sa.Uuid(), sa.ForeignKey("sb_game_rounds.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "request_id", name="uq_sb_coin_txns_request"),
    )
    op.create_index("ix_sb_coin_txns_history", "sb_coin_txns", ["user_id", "pk"])

    op.create_table(
        "sb_ad_rewards",
        _pk(),
        sa.Column("nonce", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("sb_users.id"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("coins", sa.Integer(), nullable=False),
        sa.Column("transaction_id", sa.String(128), nullable=True, unique=True),
        sa.Column("ad_unit", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("credited_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_sb_ad_rewards_user_id", "sb_ad_rewards", ["user_id"])


def downgrade() -> None:
    for table in ("sb_ad_rewards", "sb_coin_txns", "sb_game_rounds", "sb_sessions", "sb_users"):
        op.drop_table(table)
