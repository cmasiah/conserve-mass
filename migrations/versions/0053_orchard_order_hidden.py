"""Orchard: a member can take an order off their own Order History

Revision ID: 0053_orchard_order_hidden
Revises: 0052_orchard_copy_jobs
Create Date: 2026-12-11
"""
import sqlalchemy as sa
from alembic import op


revision = "0053_orchard_order_hidden"
down_revision = "0052_orchard_copy_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("orchard_orders") as b:
        b.add_column(sa.Column("member_hidden", sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("orchard_orders") as b:
        b.drop_column("member_hidden")
