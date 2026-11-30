"""Bulk returns: where the return contract was made (destination = hauled)

Revision ID: 0031_return_location
Revises: 0030_hauls_phase1
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "0031_return_location"
down_revision = "0030_hauls_phase1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("bulk_returns")}
    if "location_id" not in cols:
        op.add_column("bulk_returns", sa.Column("location_id", sa.BigInteger(), nullable=True))
    if "system_id" not in cols:
        op.add_column("bulk_returns", sa.Column("system_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("bulk_returns") as b:
        b.drop_column("system_id")
        b.drop_column("location_id")
