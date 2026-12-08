"""Cherry Repository: the tracked character's item-exchange contracts

Revision ID: 0043_cherry_contracts
Revises: 0042_cherry_boxes
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0043_cherry_contracts"
down_revision = "0042_cherry_boxes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cherry_contracts",
        sa.Column("contract_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("price", sa.Float, nullable=False, server_default="0"),
        sa.Column("date_issued", sa.DateTime, nullable=False),
        sa.Column("date_completed", sa.DateTime),
    )
    op.create_table(
        "cherry_contract_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("contract_id", sa.BigInteger, sa.ForeignKey("cherry_contracts.contract_id", ondelete="CASCADE"), nullable=False),
        sa.Column("type_id", sa.BigInteger, nullable=False),
        sa.Column("quantity", sa.BigInteger, nullable=False),
        sa.Column("kind", sa.String(4), nullable=False, server_default="item"),
    )
    op.create_index("ix_cherry_contract_items_contract_id", "cherry_contract_items", ["contract_id"])


def downgrade() -> None:
    op.drop_table("cherry_contract_items")
    op.drop_table("cherry_contracts")
