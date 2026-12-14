"""The messages the bot keeps in Discord channels, written and edited on the Discord page.

Revision ID: 0058_discord_posts
Revises: 0057_customer_alerts
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op


revision = "0058_discord_posts"
down_revision = "0057_customer_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "discord_posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False, server_default="custom", index=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("channel_id", sa.BigInteger()),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("live_body", sa.Text()),
        sa.Column("message_id", sa.BigInteger()),
        sa.Column("posted_channel_id", sa.BigInteger()),
        sa.Column("posted_hash", sa.String(16)),
        sa.Column("posted_at", sa.DateTime()),
        sa.Column("error", sa.Text()),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("discord_posts")
