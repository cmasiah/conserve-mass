"""Bring two columns in line with the models: a contract's bulk job is a real foreign key
(deleting the job clears it), and every account has a creation time.

Before this, tests (built from the models) had the key and real databases did not.

Revision ID: 0056_contract_job_fk
Revises: 0055_wallet_journal_per_wallet
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op


revision = "0056_contract_job_fk"
down_revision = "0055_wallet_journal_per_wallet"
branch_labels = None
depends_on = None

FK = "fk_contracts_job_id_bulk_jobs"


def upgrade() -> None:
    # A job id that points at a deleted job would break the copy into the new table.
    op.execute("UPDATE contracts SET job_id = NULL WHERE job_id IS NOT NULL "
               "AND job_id NOT IN (SELECT id FROM bulk_jobs)")
    with op.batch_alter_table("contracts", recreate="always") as b:
        b.create_foreign_key(FK, "bulk_jobs", ["job_id"], ["id"], ondelete="SET NULL")

    op.execute("UPDATE accounts SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL")
    with op.batch_alter_table("accounts") as b:
        b.alter_column("created_at", existing_type=sa.DateTime(), nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("accounts") as b:
        b.alter_column("created_at", existing_type=sa.DateTime(), nullable=True)
    with op.batch_alter_table("contracts", recreate="always") as b:
        b.drop_constraint(FK, type_="foreignkey")
