"""Customers can ask for a DM when their haul is picked up. Off for everyone until they switch it on.

Revision ID: 0062_pickup_alerts
Revises: 0061_pair_links
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op


revision = "0062_pickup_alerts"
down_revision = "0061_pair_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hv2_discord_users") as b:
        b.add_column(sa.Column("pickup_alerts", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("hv2_discord_users") as b:
        b.drop_column("pickup_alerts")
