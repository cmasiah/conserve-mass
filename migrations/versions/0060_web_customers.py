"""Customers who sign in on the public hauling site.

Revision ID: 0060_web_customers
Revises: 0059_dm_fields
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op


revision = "0060_web_customers"
down_revision = "0059_dm_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hv2_web_customers",
        sa.Column("character_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("character_name", sa.String(64), nullable=False, server_default=""),
        sa.Column("corporation_id", sa.BigInteger()),
        sa.Column("alliance_id", sa.BigInteger()),
        sa.Column("first_seen", sa.DateTime(), nullable=False),
        sa.Column("last_seen", sa.DateTime(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("hv2_web_customers")
