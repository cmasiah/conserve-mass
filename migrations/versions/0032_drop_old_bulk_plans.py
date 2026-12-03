"""Drop what the hauls redesign replaced: the old per-job plans and the single guessed
return contract on each bulk job (returns live in bulk_returns now)

Revision ID: 0032_drop_old_bulk_plans
Revises: 0031_return_location
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "0032_drop_old_bulk_plans"
down_revision = "0031_return_location"
branch_labels = None
depends_on = None

OLD = ("return_contract_id", "return_type", "return_status", "return_price_isk")


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "bulk_plans" in insp.get_table_names():
        op.drop_table("bulk_plans")
    cols = {c["name"] for c in insp.get_columns("bulk_jobs")}
    gone = [c for c in OLD if c in cols]
    if gone:
        with op.batch_alter_table("bulk_jobs") as b:
            for c in gone:
                b.drop_column(c)


def downgrade() -> None:
    with op.batch_alter_table("bulk_jobs") as b:
        b.add_column(sa.Column("return_contract_id", sa.BigInteger(), nullable=True))
        b.add_column(sa.Column("return_type", sa.String(16), nullable=True))
        b.add_column(sa.Column("return_status", sa.String(24), nullable=True))
        b.add_column(sa.Column("return_price_isk", sa.Float(), nullable=True))
    op.create_table(
        "bulk_plans",
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("bulk_jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("data", sa.Text(), nullable=False),
        sa.Column("done", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
