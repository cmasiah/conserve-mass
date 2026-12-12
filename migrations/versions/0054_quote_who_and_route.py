"""Hauling v2: a Discord quote keeps who asked and the route as fields (for won/lost)

Revision ID: 0054_quote_who_and_route
Revises: 0053_orchard_order_hidden
Create Date: 2026-12-12
"""
import sqlalchemy as sa
from alembic import op


revision = "0054_quote_who_and_route"
down_revision = "0053_orchard_order_hidden"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hv2_price_snapshots") as b:
        b.add_column(sa.Column("discord_user_id", sa.BigInteger, nullable=True))
        b.add_column(sa.Column("character_id", sa.BigInteger, nullable=True))
        b.add_column(sa.Column("pickup", sa.String(64), nullable=True))
        b.add_column(sa.Column("dest", sa.String(64), nullable=True))
        b.add_column(sa.Column("m3", sa.Float, nullable=True))
        b.add_column(sa.Column("collateral", sa.Float, nullable=True))
        b.create_index("ix_hv2_price_snapshots_discord_user_id", ["discord_user_id"])
        b.create_index("ix_hv2_price_snapshots_character_id", ["character_id"])


def downgrade() -> None:
    with op.batch_alter_table("hv2_price_snapshots") as b:
        b.drop_index("ix_hv2_price_snapshots_character_id")
        b.drop_index("ix_hv2_price_snapshots_discord_user_id")
        for c in ("collateral", "m3", "dest", "pickup", "character_id", "discord_user_id"):
            b.drop_column(c)
