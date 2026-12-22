"""A reprocessing job keeps the wallet journal lines of the reprocessing tax paid for it, so
its price can carry the exact amount back to the customer.

Revision ID: 0067_reprocess_tax
Revises: 0066_reprocess_jobs
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op


revision = "0067_reprocess_tax"
down_revision = "0066_reprocess_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.add_column(sa.Column("reprocess_taxes", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_column("reprocess_taxes")
