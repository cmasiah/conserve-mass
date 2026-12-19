"""Industry jobs remember which blueprint item they hold, so the Blueprints page can say a
blueprint is in a job (and which) rather than "unknown location".

Revision ID: 0064_job_blueprint
Revises: 0063_cherry_exclude
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op


revision = "0064_job_blueprint"
down_revision = "0063_cherry_exclude"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("industry_jobs", "cherry_copy_jobs"):
        with op.batch_alter_table(table) as b:
            b.add_column(sa.Column("blueprint_id", sa.BigInteger(), nullable=True))
            b.create_index(f"ix_{table}_blueprint_id", ["blueprint_id"])


def downgrade() -> None:
    for table in ("industry_jobs", "cherry_copy_jobs"):
        with op.batch_alter_table(table) as b:
            b.drop_index(f"ix_{table}_blueprint_id")
            b.drop_column("blueprint_id")
