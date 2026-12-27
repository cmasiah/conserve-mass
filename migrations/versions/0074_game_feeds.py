"""A character's mining ledger, and the game's notifications worth acting on.

Revision ID: 0074_game_feeds
Revises: 0073_build_sales
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0074_game_feeds"
down_revision = "0073_build_sales"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "mining_ledger" not in tables:
        op.create_table(
            "mining_ledger",
            sa.Column("character_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("day", sa.String(10), primary_key=True),
            sa.Column("solar_system_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("quantity", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=False))
    if "game_notifications" not in tables:
        op.create_table(
            "game_notifications",
            sa.Column("notification_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("character_id", sa.BigInteger(), nullable=False),
            sa.Column("type", sa.String(64), nullable=False),
            sa.Column("timestamp", sa.DateTime(), nullable=False),
            sa.Column("text", sa.Text(), nullable=False, server_default=""),
            sa.Column("dismissed_at", sa.DateTime()),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False))
        for col in ("character_id", "type", "timestamp"):
            op.create_index(f"ix_game_notifications_{col}", "game_notifications", [col])


def downgrade() -> None:
    op.drop_table("game_notifications")
    op.drop_table("mining_ledger")
