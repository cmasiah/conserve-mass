"""Manufacturing: hand-set sell prices and blueprint copy costs, with history

Revision ID: 0023_mfg_price_notes
Revises: 0022_manufacturing
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0023_mfg_price_notes"
down_revision = "0022_manufacturing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "mfg_price_notes" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "mfg_price_notes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("type_id", sa.BigInteger(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("note", sa.String(200), nullable=False, server_default=""),
        sa.Column("set_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_mfg_price_notes_kind", "mfg_price_notes", ["kind"])
    op.create_index("ix_mfg_price_notes_type_id", "mfg_price_notes", ["type_id"])


def downgrade() -> None:
    op.drop_table("mfg_price_notes")
