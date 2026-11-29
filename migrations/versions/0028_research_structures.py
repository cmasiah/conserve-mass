"""Manufacturing structures: a research role (copying, ME/TE, invention)

Revision ID: 0028_research_structures
Revises: 0027_wallet_orders_pi
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0028_research_structures"
down_revision = "0027_wallet_orders_pi"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("mfg_structures")}
    if "pinned_research" not in cols:
        op.add_column("mfg_structures", sa.Column("pinned_research", sa.Boolean(), nullable=False,
                                                  server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("mfg_structures") as b:
        b.drop_column("pinned_research")
