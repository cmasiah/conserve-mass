"""Planetary Interaction: a snapshot of each colony per sync, for real output and ISK

Revision ID: 0048_pi_samples
Revises: 0047_quote_markup
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op


revision = "0048_pi_samples"
down_revision = "0047_quote_markup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pi_samples",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("character_id", sa.BigInteger, nullable=False),
        sa.Column("planet_id", sa.BigInteger, nullable=False),
        sa.Column("taken_at", sa.DateTime, nullable=False),
        sa.Column("data", sa.Text, nullable=False, server_default="{}"),
    )
    op.create_index("ix_pi_samples_character_id", "pi_samples", ["character_id"])
    op.create_index("ix_pi_samples_planet_id", "pi_samples", ["planet_id"])
    op.create_index("ix_pi_samples_taken_at", "pi_samples", ["taken_at"])


def downgrade() -> None:
    op.drop_table("pi_samples")
