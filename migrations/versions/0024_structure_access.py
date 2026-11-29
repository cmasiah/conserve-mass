"""Structures no character can read: count failed lookups and remember who was refused,
so lookups back off instead of repeating 403s

Revision ID: 0024_structure_access
Revises: 0023_mfg_price_notes
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0024_structure_access"
down_revision = "0023_mfg_price_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("locations")}
    if "access_fails" not in cols:
        op.add_column("locations", sa.Column("access_fails", sa.Integer(), nullable=False,
                                             server_default="0"))
    if "denied" not in cols:
        op.add_column("locations", sa.Column("denied", sa.Text(), nullable=False,
                                             server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("locations") as b:
        b.drop_column("denied")
        b.drop_column("access_fails")
