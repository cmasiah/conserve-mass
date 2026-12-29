"""The build task list is gone: no page has shown it since the Manufacturing page went.
Drops its table and the setting of the 'Auto haul tasks' switch that fed it.

Revision ID: 0077_drop_mfg_tasks
Revises: 0076_cherry_pastes
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0077_drop_mfg_tasks"
down_revision = "0076_cherry_pastes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "mfg_tasks" in tables:
        op.drop_table("mfg_tasks")
    if "settings" in tables:
        bind.execute(sa.text("DELETE FROM settings WHERE key = 'restock:auto_tasks'"))


def downgrade() -> None:
    if "mfg_tasks" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "mfg_tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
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
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("owner_id", sa.String(36), nullable=False, server_default=""),
        sa.Column("status", sa.String(8), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("done_at", sa.DateTime(), nullable=True),
        sa.Column("to_watch_id", sa.Integer(), nullable=True),
        sa.Column("to_site_id", sa.BigInteger(), nullable=True),
        sa.Column("baseline", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("done_how", sa.String(12), nullable=False, server_default=""),
    )
