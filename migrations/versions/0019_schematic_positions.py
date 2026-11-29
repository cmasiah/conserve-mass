"""map_systems.sx / sy: the in-game 2D map's schematic position of each system

From CCP's static data (mapSolarSystems.jsonl, position2D), downloaded on request.

Revision ID: 0019_schematic_positions
Revises: 0018_reread_contracts
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0019_schematic_positions"
down_revision = "0018_reread_contracts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("map_systems")}
    for name in ("sx", "sy"):
        if name not in cols:
            op.add_column("map_systems", sa.Column(name, sa.Float(), nullable=True))


def downgrade() -> None:
    pass
