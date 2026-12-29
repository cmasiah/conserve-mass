"""Copying jobs kept as history: who copied what for the corporation, and how many copies.

Revision ID: 0079_cherry_copy_log
Revises: 0078_bulk_return_shares
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0079_cherry_copy_log"
down_revision = "0078_bulk_return_shares"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "cherry_copy_log" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "cherry_copy_log",
            sa.Column("job_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("corporation_id", sa.BigInteger(), nullable=False),
            sa.Column("installer_id", sa.BigInteger(), nullable=False),
            sa.Column("blueprint_type_id", sa.BigInteger(), nullable=False),
            sa.Column("runs", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("licensed_runs", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("start_date", sa.DateTime(), nullable=False),
            sa.Column("end_date", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_cherry_copy_log_corporation_id", "cherry_copy_log", ["corporation_id"])
        op.create_index("ix_cherry_copy_log_installer_id", "cherry_copy_log", ["installer_id"])
        op.create_index("ix_cherry_copy_log_start_date", "cherry_copy_log", ["start_date"])
    # The copy-job read now asks for finished jobs too: forget what was kept of the old read.
    op.execute("DELETE FROM sync_state WHERE key LIKE 'cjobs:corp:%'")


def downgrade() -> None:
    op.drop_table("cherry_copy_log")
