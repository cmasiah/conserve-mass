"""A build's products sold by contract, or typed in by hand, so a hull sold off the market
reaches its build's actual profit.

Revision ID: 0073_build_sales
Revises: 0072_job_history
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0073_build_sales"
down_revision = "0072_job_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "build_sales" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "build_sales",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("contract_id", sa.BigInteger()),
        sa.Column("seller_id", sa.BigInteger()),
        sa.Column("buyer_id", sa.BigInteger()),
        sa.Column("date", sa.DateTime(), nullable=False),
        sa.Column("type_id", sa.BigInteger(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("price", sa.Float(), nullable=False, server_default="0"),
        sa.Column("price_typed", sa.Float()),
        sa.Column("build_id", sa.String(16)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("contract_id", "type_id", name="uq_build_sales_contract_type"))
    for col in ("contract_id", "date", "type_id", "build_id"):
        op.create_index(f"ix_build_sales_{col}", "build_sales", [col])


def downgrade() -> None:
    op.drop_table("build_sales")
