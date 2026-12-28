"""A log of what each paste into an Orchard container changed, to look back over.

Revision ID: 0076_cherry_pastes
Revises: 0075_build_buys
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0076_cherry_pastes"
down_revision = "0075_build_buys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "cherry_pastes" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "cherry_pastes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("box_name", sa.String(200), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("who", sa.String(100), nullable=False, server_default=""),
        sa.Column("units_in", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("units_out", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("summary", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("lines", sa.Text(), nullable=False, server_default="[]"),
    )
    op.create_index("ix_cherry_pastes_box_name", "cherry_pastes", ["box_name"])
    op.create_index("ix_cherry_pastes_at", "cherry_pastes", ["at"])


def downgrade() -> None:
    op.drop_table("cherry_pastes")
