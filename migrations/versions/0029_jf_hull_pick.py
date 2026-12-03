"""Jump planner: pick one owned JF hull per pilot (its fit is read from assets)

Revision ID: 0029_jf_hull_pick
Revises: 0028_research_structures
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0029_jf_hull_pick"
down_revision = "0028_research_structures"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("jump_pilots")}
    if "ship_item_id" not in cols:
        op.add_column("jump_pilots", sa.Column("ship_item_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jump_pilots") as b:
        b.drop_column("ship_item_id")
