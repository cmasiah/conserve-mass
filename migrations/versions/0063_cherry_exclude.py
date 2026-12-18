"""A Cherry Orchard container can be left out of the numbers (still searchable).

Revision ID: 0063_cherry_exclude
Revises: 0062_pickup_alerts
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op


revision = "0063_cherry_exclude"
down_revision = "0062_pickup_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("cherry_boxes") as b:
        b.add_column(sa.Column("excluded", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("cherry_boxes") as b:
        b.drop_column("excluded")
