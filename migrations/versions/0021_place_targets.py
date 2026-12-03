"""place_targets: min / max stock for an item in one watched place

Materials already has min / max per item across all watched places (material_targets).
With several stockpiles, each can have its own levels too.

Revision ID: 0021_place_targets
Revises: 0020_queue_alerts
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0021_place_targets"
down_revision = "0020_queue_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "place_targets" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "place_targets",
            sa.Column("type_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("watch_id", sa.Integer(), sa.ForeignKey("asset_watches.id", ondelete="CASCADE"),
                      primary_key=True),
            sa.Column("min_qty", sa.BigInteger(), nullable=True),
            sa.Column("max_qty", sa.BigInteger(), nullable=True),
        )


def downgrade() -> None:
    op.drop_table("place_targets")
