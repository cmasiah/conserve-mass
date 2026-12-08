"""Wallet history: balance snapshots and the running balance on each journal line

Revision ID: 0041_wallet_history
Revises: 0040_cherry_paste
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "0041_wallet_history"
down_revision = "0040_cherry_paste"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "balance" not in {c["name"] for c in insp.get_columns("wallet_journal")}:
        op.add_column("wallet_journal", sa.Column("balance", sa.Float(), nullable=True))
    if "wallet_balances" not in insp.get_table_names():
        op.create_table("wallet_balances",
                        sa.Column("id", sa.Integer(), primary_key=True),
                        sa.Column("owner_type", sa.String(12), nullable=False),
                        sa.Column("owner_id", sa.BigInteger(), nullable=False),
                        sa.Column("division", sa.Integer(), nullable=False, server_default="0"),
                        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
                        sa.Column("balance", sa.Float(), nullable=False))
        op.create_index("ix_wallet_balances_owner_type", "wallet_balances", ["owner_type"])
        op.create_index("ix_wallet_balances_owner_id", "wallet_balances", ["owner_id"])
        op.create_index("ix_wallet_balances_at", "wallet_balances", ["at"])


def downgrade() -> None:
    op.drop_table("wallet_balances")
    with op.batch_alter_table("wallet_journal") as b:
        b.drop_column("balance")
