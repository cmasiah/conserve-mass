"""Planet output kept as one line per planet and day, so the page never reads every snapshot.

Revision ID: 0080_pi_days
Revises: 0079_cherry_copy_log
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op

revision = "0080_pi_days"
down_revision = "0079_cherry_copy_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "pi_days" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "pi_days",
            sa.Column("character_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("planet_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("day", sa.String(10), primary_key=True),
            sa.Column("made", sa.Float(), nullable=False, server_default="0"),
            sa.Column("hauled", sa.Float(), nullable=False, server_default="0"),
            sa.Column("down_h", sa.Float(), nullable=False, server_default="0"),
            sa.Column("full_h", sa.Float(), nullable=False, server_default="0"),
            sa.Column("units", sa.Text(), nullable=False, server_default="{}"),
        )
    # The first planet sync after this adds the snapshots up into it (pi.roll_up).


def downgrade() -> None:
    op.drop_table("pi_days")
