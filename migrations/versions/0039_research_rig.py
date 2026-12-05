"""A research rig tier on each structure (time and cost of ME/TE research)

Revision ID: 0039_research_rig
Revises: 0038_cherry
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "0039_research_rig"
down_revision = "0038_cherry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("mfg_structures")}
    if "research_rig" not in cols:
        op.add_column("mfg_structures", sa.Column("research_rig", sa.String(4), nullable=False,
                                                  server_default="none"))


def downgrade() -> None:
    with op.batch_alter_table("mfg_structures") as b:
        b.drop_column("research_rig")
