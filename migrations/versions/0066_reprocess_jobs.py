"""A bulk job can be a reprocessing job: its loot is reprocessed at the drop-off and what
comes back to the customer is the minerals, optionally moved in-system to another station
(the Sotiyo) first.

Revision ID: 0066_reprocess_jobs
Revises: 0065_job_cost
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op


revision = "0066_reprocess_jobs"
down_revision = "0065_job_cost"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.add_column(sa.Column("reprocess", sa.Boolean(), nullable=False, server_default="0"))
        b.add_column(sa.Column("reprocess_move", sa.Boolean(), nullable=False, server_default="1"))


def downgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_column("reprocess_move")
        b.drop_column("reprocess")
