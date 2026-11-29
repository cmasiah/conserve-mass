"""Bulk jobs: authorized requesters only; undo automatic return-contract matches.

The first version treated any 0-ISK item exchange to the corp as a bulk job, and any
contract the corp issued to one of those people (market sales!) as the paid return. This:
  - seeds the authorized requester list (editable on Hauling Contracts > Bulk jobs);
    the next sync drops jobs from anyone else, with their earnings and collateral;
  - clears every automatic return-contract match: jobs it marked delivered/paid go back
    to "accepted" and the price it recorded is removed (manual entries are kept);
  - drops bulk alerts still waiting to be sent.

Revision ID: 0017_bulk_requesters
Revises: 0016_bulk_plans
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0017_bulk_requesters"
down_revision = "0016_bulk_plans"
branch_labels = None
depends_on = None

SEED = "Small Industries Services\nGotime Industries"


def upgrade() -> None:
    bind = op.get_bind()
    have = bind.execute(sa.text("SELECT 1 FROM settings WHERE key = 'bulk:requesters'")).first()
    if not have:
        bind.execute(sa.text("INSERT INTO settings (key, value) VALUES ('bulk:requesters', :v)"),
                     {"v": SEED})
    # Jobs the matcher closed: back to accepted, its price and payment removed.
    op.execute("UPDATE bulk_jobs SET status = 'accepted', delivered_at = NULL "
               "WHERE return_contract_id IS NOT NULL AND status = 'delivered'")
    op.execute("UPDATE bulk_jobs SET agreed_reward_isk = NULL "
               "WHERE return_price_isk IS NOT NULL AND agreed_reward_isk = return_price_isk")
    op.execute("UPDATE bulk_jobs SET return_contract_id = NULL, return_type = NULL, "
               "return_status = NULL, return_price_isk = NULL, paid_at = NULL")
    op.execute("UPDATE notifications SET status = 'dropped', error = 'bulk alerts reset' "
               "WHERE status = 'pending' AND kind IN ('bulk_job', 'bulk_expiring')")


def downgrade() -> None:
    pass
