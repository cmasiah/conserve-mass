"""Cherry: who a contract went to, blueprint-copy-only filter, and a three-month stock history

Revision ID: 0044_cherry_history
Revises: 0043_cherry_contracts
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0044_cherry_history"
down_revision = "0043_cherry_contracts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("cherry_contracts") as b:
        b.add_column(sa.Column("acceptor_id", sa.BigInteger))
        b.add_column(sa.Column("assignee_id", sa.BigInteger))
        b.add_column(sa.Column("availability", sa.String(16), nullable=False, server_default=""))
        b.add_column(sa.Column("relevant", sa.Boolean, nullable=False, server_default="1"))
        b.add_column(sa.Column("logged", sa.Boolean, nullable=False, server_default="0"))
        b.add_column(sa.Column("returned", sa.Boolean, nullable=False, server_default="0"))
    op.create_table(
        "cherry_history",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("at", sa.DateTime, nullable=False),
        sa.Column("contract_id", sa.BigInteger, nullable=False),
        sa.Column("type_id", sa.BigInteger, nullable=False),
        sa.Column("delta", sa.Integer, nullable=False),
        sa.Column("before", sa.Integer, nullable=False),
        sa.Column("after", sa.Integer, nullable=False),
    )
    op.create_index("ix_cherry_history_at", "cherry_history", ["at"])
    # read the contract list again so the new fields fill in
    op.get_bind().execute(sa.text("DELETE FROM sync_state WHERE key LIKE 'cherry:contracts:%'"))


def downgrade() -> None:
    op.drop_table("cherry_history")
    with op.batch_alter_table("cherry_contracts") as b:
        for c in ("returned", "logged", "relevant", "availability", "assignee_id", "acceptor_id"):
            b.drop_column(c)
