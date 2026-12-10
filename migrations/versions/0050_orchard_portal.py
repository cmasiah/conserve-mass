"""Orchard portal: corp mates who signed in, and their blueprint requests

Revision ID: 0050_orchard_portal
Revises: 0049_notification_art
Create Date: 2026-12-10
"""
import sqlalchemy as sa
from alembic import op


revision = "0050_orchard_portal"
down_revision = "0049_notification_art"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orchard_members",
        sa.Column("character_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("corporation_id", sa.BigInteger),
        sa.Column("role", sa.String(12), nullable=False, server_default="member"),
        sa.Column("first_seen", sa.DateTime, nullable=False),
        sa.Column("last_seen", sa.DateTime, nullable=False),
        sa.Column("checked_at", sa.DateTime, nullable=False))
    op.create_table(
        "orchard_orders",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("character_id", sa.BigInteger, nullable=False, index=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending", index=True),
        sa.Column("note", sa.String(300), nullable=False, server_default=""),
        sa.Column("reply", sa.String(300), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("decided_at", sa.DateTime),
        sa.Column("contract_id", sa.BigInteger))
    op.create_table(
        "orchard_order_lines",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("order_id", sa.Integer, sa.ForeignKey("orchard_orders.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("type_id", sa.BigInteger, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("asked", sa.Integer, nullable=False),
        sa.Column("runs", sa.Integer, nullable=False),
        sa.Column("copies", sa.Integer, nullable=False, server_default="1"))


def downgrade() -> None:
    op.drop_table("orchard_order_lines")
    op.drop_table("orchard_orders")
    op.drop_table("orchard_members")
