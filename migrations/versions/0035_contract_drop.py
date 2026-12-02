"""A bulk contract can have its own drop-off system

Revision ID: 0035_contract_drop
Revises: 0034_cost_on_couriers
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "0035_contract_drop"
down_revision = "0034_cost_on_couriers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("contracts")}
    with op.batch_alter_table("contracts") as b:
        if "drop_system_id" not in cols:
            b.add_column(sa.Column("drop_system_id", sa.Integer(), nullable=True))
        if "drop_manual" not in cols:
            b.add_column(sa.Column("drop_manual", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("contracts") as b:
        b.drop_column("drop_manual")
        b.drop_column("drop_system_id")
