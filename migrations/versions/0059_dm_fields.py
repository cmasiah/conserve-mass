"""A queued customer DM can carry a card's fields (Volume, Reward, ...) beside its text.

Revision ID: 0059_dm_fields
Revises: 0058_discord_posts
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op


revision = "0059_dm_fields"
down_revision = "0058_discord_posts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hv2_customer_dms") as b:
        b.add_column(sa.Column("fields", sa.Text()))          # JSON: [[name, value, inline], ...]


def downgrade() -> None:
    with op.batch_alter_table("hv2_customer_dms") as b:
        b.drop_column("fields")
