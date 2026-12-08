"""Hauling v2: a hidden raise on quotes for chosen Discord accounts and customer groups

Revision ID: 0047_quote_markup
Revises: 0046_hauling_v2
Create Date: 2026-12-07
"""
import sqlalchemy as sa
from alembic import op

revision = "0047_quote_markup"
down_revision = "0046_hauling_v2"
branch_labels = None
depends_on = None

TABLES = ("hv2_discord_users", "hv2_customer_groups")


def upgrade() -> None:
    # Columns with a default only: an older image still runs on this database.
    for table in TABLES:
        op.add_column(table, sa.Column("markup_min", sa.Float, nullable=False, server_default="0"))
        op.add_column(table, sa.Column("markup_max", sa.Float, nullable=False, server_default="0"))


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_column("markup_max")
            batch.drop_column("markup_min")
