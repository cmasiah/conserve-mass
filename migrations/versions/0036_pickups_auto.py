"""Remember that a job's pickups were ticked automatically once

Revision ID: 0036_pickups_auto
Revises: 0035_contract_drop
Create Date: 2026-12-03
"""
import sqlalchemy as sa
from alembic import op

revision = "0036_pickups_auto"
down_revision = "0035_contract_drop"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("bulk_jobs")}
    if "pickups_auto" not in cols:
        with op.batch_alter_table("bulk_jobs") as b:
            b.add_column(sa.Column("pickups_auto", sa.Boolean(), nullable=False, server_default="0"))
        # Jobs that exist now are treated as already done: your ticks and undos stay as they are.
        op.execute("UPDATE bulk_jobs SET pickups_auto = 1")


def downgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_column("pickups_auto")
