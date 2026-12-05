"""Builds and tasks belong to a character; tasks point at their project by id

Revision ID: 0037_mfg_owner
Revises: 0036_pickups_auto
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = "0037_mfg_owner"
down_revision = "0036_pickups_auto"
branch_labels = None
depends_on = None


def _cols(t):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(t)}


def upgrade() -> None:
    if "owner_id" not in _cols("mfg_projects"):
        with op.batch_alter_table("mfg_projects") as b:
            b.add_column(sa.Column("owner_id", sa.BigInteger(), nullable=False, server_default="0"))
            b.create_index("ix_mfg_projects_owner_id", ["owner_id"])
    c = _cols("mfg_tasks")
    if "owner_id" not in c:
        with op.batch_alter_table("mfg_tasks") as b:
            b.add_column(sa.Column("owner_id", sa.BigInteger(), nullable=False, server_default="0"))
            b.add_column(sa.Column("project_id", sa.Integer(), nullable=True))
            b.create_index("ix_mfg_tasks_owner_id", ["owner_id"])
            b.create_index("ix_mfg_tasks_project_id", ["project_id"])
            b.create_index("ix_mfg_tasks_status", ["status"])
        op.execute("UPDATE mfg_tasks SET project_id = (SELECT p.id FROM mfg_projects p "
                   "WHERE p.name = mfg_tasks.project AND p.is_draft = 0 ORDER BY p.id LIMIT 1) "
                   "WHERE project != ''")


def downgrade() -> None:
    with op.batch_alter_table("mfg_tasks") as b:
        b.drop_index("ix_mfg_tasks_status")
        b.drop_index("ix_mfg_tasks_project_id")
        b.drop_index("ix_mfg_tasks_owner_id")
        b.drop_column("project_id")
        b.drop_column("owner_id")
    with op.batch_alter_table("mfg_projects") as b:
        b.drop_index("ix_mfg_projects_owner_id")
        b.drop_column("owner_id")
