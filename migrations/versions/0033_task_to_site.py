"""Manufacturing haul tasks: the structure goods are hauled to (build at a structure)

Revision ID: 0033_task_to_site
Revises: 0032_drop_old_bulk_plans
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "0033_task_to_site"
down_revision = "0032_drop_old_bulk_plans"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("mfg_tasks")}
    if "to_site_id" not in cols:
        op.add_column("mfg_tasks", sa.Column("to_site_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("mfg_tasks") as b:
        b.drop_column("to_site_id")
