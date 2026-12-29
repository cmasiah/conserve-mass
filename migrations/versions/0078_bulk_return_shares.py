"""One contract can pay for several hauling jobs: each job's part of its price.

Revision ID: 0078_bulk_return_shares
Revises: 0077_drop_mfg_tasks
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0078_bulk_return_shares"
down_revision = "0077_drop_mfg_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "bulk_return_shares" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "bulk_return_shares",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("contract_id", sa.BigInteger(), nullable=False),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("bulk_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("how", sa.String(8), nullable=False, server_default="manual"),
        sa.Column("status", sa.String(24), nullable=True),
        sa.Column("price_isk", sa.Float(), nullable=True),
        sa.UniqueConstraint("contract_id", "job_id", name="uq_bulk_return_shares"),
    )
    op.create_index("ix_bulk_return_shares_contract_id", "bulk_return_shares", ["contract_id"])
    op.create_index("ix_bulk_return_shares_job_id", "bulk_return_shares", ["job_id"])


def downgrade() -> None:
    op.drop_table("bulk_return_shares")
