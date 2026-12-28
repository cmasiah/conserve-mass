"""Materials a build bought by contract (a corp mate's minerals, say), so a purchase that never
reaches the market still counts in the build's actual profit.

Revision ID: 0075_build_buys
Revises: 0074_game_feeds
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0075_build_buys"
down_revision = "0074_game_feeds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "build_buys" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "build_buys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("contract_id", sa.BigInteger(), nullable=False),
        sa.Column("buyer_id", sa.BigInteger()),
        sa.Column("seller_id", sa.BigInteger()),
        sa.Column("date", sa.DateTime(), nullable=False),
        sa.Column("type_id", sa.BigInteger(), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("price", sa.Float(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("contract_id", "type_id", name="uq_build_buys_contract_type"))
    for col in ("contract_id", "date", "type_id"):
        op.create_index(f"ix_build_buys_{col}", "build_buys", [col])


def downgrade() -> None:
    op.drop_table("build_buys")
