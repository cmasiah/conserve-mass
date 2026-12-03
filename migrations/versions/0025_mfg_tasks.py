"""Manufacturing tasks (e.g. haul stock from one stockpile to another)

Revision ID: 0025_mfg_tasks
Revises: 0024_structure_access
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0025_mfg_tasks"
down_revision = "0024_structure_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "mfg_tasks" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "mfg_tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False, server_default="haul"),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("from_label", sa.String(200), nullable=False, server_default=""),
        sa.Column("from_system", sa.String(64), nullable=False, server_default=""),
        sa.Column("to_label", sa.String(200), nullable=False, server_default=""),
        sa.Column("to_system", sa.String(64), nullable=False, server_default=""),
        sa.Column("items", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("volume", sa.Float(), nullable=False, server_default="0"),
        sa.Column("value", sa.Float(), nullable=False, server_default="0"),
        sa.Column("project", sa.String(120), nullable=False, server_default=""),
        sa.Column("status", sa.String(8), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("done_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("mfg_tasks")
