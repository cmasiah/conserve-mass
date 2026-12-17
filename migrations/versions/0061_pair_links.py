"""Two jobs running opposite ways, quoted as one: the combined link a customer is sent.

Revision ID: 0061_pair_links
Revises: 0060_web_customers
Create Date: 2026-12-17
"""
import sqlalchemy as sa
from alembic import op


revision = "0061_pair_links"
down_revision = "0060_web_customers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hv2_pair_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("out_job_id", sa.Integer(), nullable=False, index=True),
        sa.Column("back_job_id", sa.Integer(), nullable=False, index=True),
        sa.Column("out_price", sa.Float(), nullable=False, server_default="0"),
        sa.Column("back_price", sa.Float(), nullable=False, server_default="0"),
        sa.Column("discount", sa.Float(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("hv2_pair_links")
