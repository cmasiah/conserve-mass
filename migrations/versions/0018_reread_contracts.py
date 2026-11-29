"""Re-read the corp's contract list once, so return contracts cleared by 0017 are linked
again (with the new matching: anyone in the requester's corporation counts).

Revision ID: 0018_reread_contracts
Revises: 0017_bulk_requesters
Create Date: 2026-11-28
"""
from alembic import op

revision = "0018_reread_contracts"
down_revision = "0017_bulk_requesters"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE sync_state SET etag = NULL, expires_at = NULL "
               "WHERE key LIKE 'corp_contracts:%'")


def downgrade() -> None:
    pass
