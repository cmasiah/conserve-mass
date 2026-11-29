"""Wallet transactions and journal, market orders (+ best prices), PI colonies

Revision ID: 0027_wallet_orders_pi
Revises: 0026_mfg_part3
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0027_wallet_orders_pi"
down_revision = "0026_mfg_part3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if "wallet_transactions" not in have:
        op.create_table(
            "wallet_transactions",
            sa.Column("transaction_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("owner_type", sa.String(12), nullable=False),
            sa.Column("owner_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("division", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("date", sa.DateTime(), nullable=False, index=True),
            sa.Column("type_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("quantity", sa.BigInteger(), nullable=False),
            sa.Column("unit_price", sa.Float(), nullable=False),
            sa.Column("is_buy", sa.Boolean(), nullable=False),
            sa.Column("location_id", sa.BigInteger(), nullable=True),
            sa.Column("journal_ref_id", sa.BigInteger(), nullable=True))
    if "wallet_journal" not in have:
        op.create_table(
            "wallet_journal",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("owner_type", sa.String(12), nullable=False),
            sa.Column("owner_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("division", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("date", sa.DateTime(), nullable=False, index=True),
            sa.Column("ref_type", sa.String(48), nullable=False, index=True),
            sa.Column("amount", sa.Float(), nullable=False, server_default="0"),
            sa.Column("context_id", sa.BigInteger(), nullable=True, index=True),
            sa.Column("context_id_type", sa.String(32), nullable=False, server_default=""),
            sa.Column("description", sa.String(300), nullable=False, server_default=""))
    if "market_orders" not in have:
        op.create_table(
            "market_orders",
            sa.Column("order_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("owner_type", sa.String(12), nullable=False),
            sa.Column("owner_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("character_id", sa.BigInteger(), nullable=True),
            sa.Column("type_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("location_id", sa.BigInteger(), nullable=False),
            sa.Column("region_id", sa.BigInteger(), nullable=False),
            sa.Column("price", sa.Float(), nullable=False),
            sa.Column("volume_remain", sa.BigInteger(), nullable=False),
            sa.Column("volume_total", sa.BigInteger(), nullable=False),
            sa.Column("is_buy", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("issued", sa.DateTime(), nullable=False),
            sa.Column("duration", sa.Integer(), nullable=False, server_default="90"),
            sa.Column("updated_at", sa.DateTime(), nullable=False))
    if "market_best" not in have:
        op.create_table(
            "market_best",
            sa.Column("location_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("best_sell", sa.Float(), nullable=True),
            sa.Column("best_buy", sa.Float(), nullable=True),
            sa.Column("sell_ids", sa.Text(), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(), nullable=False))
    if "pi_colonies" not in have:
        op.create_table(
            "pi_colonies",
            sa.Column("character_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("planet_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("planet_type", sa.String(20), nullable=False, server_default=""),
            sa.Column("solar_system_id", sa.BigInteger(), nullable=False),
            sa.Column("upgrade_level", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("num_pins", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_update", sa.DateTime(), nullable=True),
            sa.Column("pins", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("updated_at", sa.DateTime(), nullable=False))


def downgrade() -> None:
    for t in ("pi_colonies", "market_best", "market_orders", "wallet_journal", "wallet_transactions"):
        op.drop_table(t)
