"""Orchard: copying jobs of a corporation, kept apart from the Jobs views

Revision ID: 0052_orchard_copy_jobs
Revises: 0051_orchard_marks
Create Date: 2026-12-10
"""
import sqlalchemy as sa
from alembic import op


revision = "0052_orchard_copy_jobs"
down_revision = "0051_orchard_marks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("corporations") as b:
        b.add_column(sa.Column("copy_jobs", sa.Boolean, nullable=False, server_default=sa.false()))
    op.create_table(
        "cherry_copy_jobs",
        sa.Column("job_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("corporation_id", sa.BigInteger, nullable=False, index=True),
        sa.Column("installer_id", sa.BigInteger, nullable=False),
        sa.Column("blueprint_type_id", sa.BigInteger, nullable=False),
        sa.Column("runs", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("start_date", sa.DateTime, nullable=False),
        sa.Column("end_date", sa.DateTime, nullable=False),
        sa.Column("last_seen_at", sa.DateTime, nullable=False))


def downgrade() -> None:
    op.drop_table("cherry_copy_jobs")
    with op.batch_alter_table("corporations") as b:
        b.drop_column("copy_jobs")
