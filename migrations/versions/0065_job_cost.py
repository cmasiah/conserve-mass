"""Industry jobs remember what the game charged to install them, so the Planner can check
its predicted job fees against what was really paid.

Revision ID: 0065_job_cost
Revises: 0064_job_blueprint
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op


revision = "0065_job_cost"
down_revision = "0064_job_blueprint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("industry_jobs") as b:
        b.add_column(sa.Column("cost", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("industry_jobs") as b:
        b.drop_column("cost")
