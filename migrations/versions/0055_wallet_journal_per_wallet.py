"""A wallet journal line is kept per wallet: EVE gives both sides of a transfer between two
of your wallets (character to corp, between corp divisions) the same reference id, and with
the id alone as the key the second wallet's line was dropped. The key becomes (reference id,
owner, division); ESI's 30-day journal then refills the missing sides on the next sync.

Revision ID: 0055_wallet_journal_per_wallet
Revises: 0054_quote_who_and_route
Create Date: 2026-12-12
"""
import sqlalchemy as sa
from alembic import op


revision = "0055_wallet_journal_per_wallet"
down_revision = "0054_quote_who_and_route"
branch_labels = None
depends_on = None

COLS = "id, owner_type, owner_id, division, date, ref_type, amount, context_id, context_id_type, description, balance"
INDEXES = ("owner_id", "date", "ref_type", "context_id")


def _rebuild(key: list[str], copy_sql: str) -> None:
    insp = sa.inspect(op.get_bind())
    op.create_table(
        "wallet_journal_new",
        sa.Column("id", sa.BigInteger(), nullable=False, autoincrement=False),
        sa.Column("owner_type", sa.String(12), nullable=False),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("division", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("date", sa.DateTime(), nullable=False),
        sa.Column("ref_type", sa.String(48), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False, server_default="0"),
        sa.Column("context_id", sa.BigInteger(), nullable=True),
        sa.Column("context_id_type", sa.String(32), nullable=False, server_default=""),
        sa.Column("description", sa.String(300), nullable=False, server_default=""),
        sa.Column("balance", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint(*key, name="pk_wallet_journal"))
    op.execute(copy_sql)
    for ix in insp.get_indexes("wallet_journal"):
        op.drop_index(ix["name"], table_name="wallet_journal")
    op.drop_table("wallet_journal")
    op.rename_table("wallet_journal_new", "wallet_journal")
    for c in INDEXES:
        op.create_index(f"ix_wallet_journal_{c}", "wallet_journal", [c])


def upgrade() -> None:
    key = sa.inspect(op.get_bind()).get_pk_constraint("wallet_journal")["constrained_columns"]
    if key == ["id", "owner_type", "owner_id", "division"]:
        return
    _rebuild(["id", "owner_type", "owner_id", "division"],
             f"INSERT INTO wallet_journal_new ({COLS}) SELECT {COLS} FROM wallet_journal")


def downgrade() -> None:
    # Back to one line per reference id: the first one stored is kept.
    _rebuild(["id"], f"INSERT INTO wallet_journal_new ({COLS}) SELECT {COLS} FROM wallet_journal "
                     "WHERE rowid IN (SELECT min(rowid) FROM wallet_journal GROUP BY id)")
