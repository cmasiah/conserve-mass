"""Indexes for the columns pages and background jobs filter on most

Revision ID: 0045_audit_indexes
Revises: 0044_cherry_history
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0045_audit_indexes"
down_revision = "0044_cherry_history"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_notifications_status", "notifications", ["status"]),         # outbox poll, every 20s
    ("ix_contracts_type_status", "contracts", ["type", "status"]),    # every contract list
    ("ix_contracts_completed", "contracts", ["date_completed"]),      # revenue and history
    ("ix_assets_location_id", "assets", ["location_id"]),             # hangar and container lookups
    ("ix_locations_system_id", "locations", ["system_id"]),           # contracts by system
)


def _existing(table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    # Indexes only: no column or data changes, so an older image still runs on this database.
    for name, table, cols in INDEXES:
        if name not in _existing(table):
            op.create_index(name, table, cols)


def downgrade() -> None:
    for name, table, _cols in INDEXES:
        if name in _existing(table):
            op.drop_index(name, table_name=table)
