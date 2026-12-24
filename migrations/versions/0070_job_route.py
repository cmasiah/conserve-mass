"""A route set by hand on a bulk job: its goods go out from where the contracts are to these
systems (a customer who contracted everything at the hub for delivery to many stations).

Revision ID: 0070_job_route
Revises: 0069_job_discount
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0070_job_route"
down_revision = "0069_job_discount"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.add_column(sa.Column("route", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_column("route")
