"""Manufacturing part 3: haul tasks that close themselves, reprocessing data for
unrefined reactions, Jita order-book depth

Revision ID: 0026_mfg_part3
Revises: 0025_mfg_tasks
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0026_mfg_part3"
down_revision = "0025_mfg_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())
    cols = {c["name"] for c in insp.get_columns("mfg_tasks")}
    if "to_watch_id" not in cols:
        op.add_column("mfg_tasks", sa.Column("to_watch_id", sa.Integer(), nullable=True))
    if "baseline" not in cols:
        op.add_column("mfg_tasks", sa.Column("baseline", sa.Text(), nullable=False, server_default="{}"))
    if "done_how" not in cols:
        op.add_column("mfg_tasks", sa.Column("done_how", sa.String(12), nullable=False, server_default=""))
    if "sde_type_materials" not in tables:
        op.create_table("sde_type_materials",
                        sa.Column("type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
                        sa.Column("material_type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
                        sa.Column("quantity", sa.Integer(), nullable=False))
    if "market_depth" not in tables:
        op.create_table("market_depth",
                        sa.Column("type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
                        sa.Column("levels", sa.Text(), nullable=False, server_default="[]"),
                        sa.Column("updated_at", sa.DateTime(), nullable=False))


def downgrade() -> None:
    op.drop_table("market_depth")
    op.drop_table("sde_type_materials")
    with op.batch_alter_table("mfg_tasks") as b:
        b.drop_column("done_how")
        b.drop_column("baseline")
        b.drop_column("to_watch_id")
