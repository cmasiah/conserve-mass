"""Every market order we've seen, kept after it closes. ESI lists closed orders for 90 days
and the game shows 30; from here on they stay.

Revision ID: 0068_order_records
Revises: 0067_reprocess_tax
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0068_order_records"
down_revision = "0067_reprocess_tax"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "order_records" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "order_records",
        sa.Column("order_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("owner_type", sa.String(12), nullable=False),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("character_id", sa.BigInteger(), nullable=True),
        sa.Column("type_id", sa.BigInteger(), nullable=False),
        sa.Column("location_id", sa.BigInteger(), nullable=False),
        sa.Column("region_id", sa.BigInteger(), nullable=False),
        sa.Column("price", sa.Float(), nullable=False),
        sa.Column("volume_remain", sa.BigInteger(), nullable=False),
        sa.Column("volume_total", sa.BigInteger(), nullable=False),
        sa.Column("is_buy", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("placed", sa.DateTime(), nullable=False),
        sa.Column("issued", sa.DateTime(), nullable=False),
        sa.Column("duration", sa.Integer(), nullable=False, server_default="90"),
        sa.Column("state", sa.String(12), nullable=False, server_default="open"),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False))
    for col in ("owner_id", "type_id", "placed", "state"):
        op.create_index(f"ix_order_records_{col}", "order_records", [col])


def downgrade() -> None:
    op.drop_table("order_records")
