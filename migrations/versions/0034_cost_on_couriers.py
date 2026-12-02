"""Haul trip costs can be booked on a courier contract as well as a bulk job

Revision ID: 0034_cost_on_couriers
Revises: 0033_task_to_site
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "0034_cost_on_couriers"
down_revision = "0033_task_to_site"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("bulk_costs")}
    with op.batch_alter_table("bulk_costs") as b:
        if "contract_id" not in cols:
            b.add_column(sa.Column("contract_id", sa.BigInteger(), nullable=True))
            b.create_index("ix_bulk_costs_contract_id", ["contract_id"])
        b.alter_column("job_id", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("bulk_costs") as b:
        b.drop_index("ix_bulk_costs_contract_id")
        b.drop_column("contract_id")
