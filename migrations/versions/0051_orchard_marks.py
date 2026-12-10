"""Orchard: blueprints marked unavailable by hand (with who and when); orders get "Contract to"
and the statuses pending / contracted / delivered / declined

Revision ID: 0051_orchard_marks
Revises: 0050_orchard_portal
Create Date: 2026-12-10
"""
import sqlalchemy as sa
from alembic import op


revision = "0051_orchard_marks"
down_revision = "0050_orchard_portal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orchard_marks",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("type_id", sa.BigInteger, nullable=False, index=True),
        sa.Column("unavailable", sa.Boolean, nullable=False, server_default="1"),
        sa.Column("by_name", sa.String(100), nullable=False, server_default=""),
        sa.Column("at", sa.DateTime, nullable=False))
    with op.batch_alter_table("orchard_orders") as b:
        b.add_column(sa.Column("contract_to", sa.String(100), nullable=False, server_default=""))
        b.add_column(sa.Column("contract_to_id", sa.BigInteger))
    op.execute("UPDATE orchard_orders SET status = 'delivered' WHERE status = 'filled'")


def downgrade() -> None:
    op.execute("UPDATE orchard_orders SET status = 'filled' WHERE status IN ('contracted', 'delivered')")
    with op.batch_alter_table("orchard_orders") as b:
        b.drop_column("contract_to_id")
        b.drop_column("contract_to")
    op.drop_table("orchard_marks")
