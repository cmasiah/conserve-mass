"""A one-time discount on a bulk job, on top of whatever its customer already gets.

Revision ID: 0069_job_discount
Revises: 0068_order_records
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0069_job_discount"
down_revision = "0068_order_records"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.add_column(sa.Column("discount", sa.Float(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_column("discount")
