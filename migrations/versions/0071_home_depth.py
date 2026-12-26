"""Sell orders in the home market (manufacturing's Fountain market), kept per item with the
volume at each price, so a build's materials can be priced bought there.

Revision ID: 0071_home_depth
Revises: 0070_job_route
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0071_home_depth"
down_revision = "0070_job_route"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "home_depth" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "home_depth",
        sa.Column("location_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("levels", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.DateTime(), nullable=False))


def downgrade() -> None:
    op.drop_table("home_depth")
