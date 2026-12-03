"""characters.queue_alerts: warn when this character's skill queue is empty or paused

Off for characters whose queue is never meant to run (e.g. only holding unallocated SP).

Revision ID: 0020_queue_alerts
Revises: 0019_schematic_positions
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0020_queue_alerts"
down_revision = "0019_schematic_positions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("characters")}
    if "queue_alerts" not in cols:
        op.add_column("characters", sa.Column("queue_alerts", sa.Boolean(), nullable=False,
                                              server_default=sa.true()))


def downgrade() -> None:
    pass
