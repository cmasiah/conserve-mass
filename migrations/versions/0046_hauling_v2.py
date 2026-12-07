"""Hauling v2: customer groups, competitor quotes, price snapshots, credit ledger, Discord users

Revision ID: 0046_hauling_v2
Revises: 0045_audit_indexes
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0046_hauling_v2"
down_revision = "0045_audit_indexes"
branch_labels = None
depends_on = None

TABLES = ("hv2_discord_users", "hv2_credit_ledger", "hv2_price_snapshots", "hv2_competitor_quotes",
          "hv2_group_members", "hv2_customer_groups")


def upgrade() -> None:
    # New tables only, plus one nullable column: an older image still runs on this database.
    op.create_table(
        "hv2_customer_groups",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(96)),
        sa.Column("tier", sa.String(16)),
        sa.Column("trusted", sa.Boolean, nullable=False, server_default="0"),
        sa.Column("discount", sa.Float, nullable=False, server_default="0"),
        sa.Column("upfront_tolerant", sa.Boolean, nullable=False, server_default="0"),
        sa.Column("quotes_blocked", sa.Boolean, nullable=False, server_default="0"),
        sa.Column("block_message", sa.Text),
        sa.Column("notes", sa.Text),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "hv2_group_members",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("group_id", sa.Integer, sa.ForeignKey("hv2_customer_groups.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("entity_id", sa.BigInteger, nullable=False),
        sa.Column("name", sa.String(96)),
        sa.Column("is_head", sa.Boolean, nullable=False, server_default="0"),
        sa.UniqueConstraint("kind", "entity_id", name="uq_hv2_member"),
    )
    op.create_index("ix_hv2_group_members_group_id", "hv2_group_members", ["group_id"])
    op.create_table(
        "hv2_competitor_quotes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("competitor", sa.String(64), nullable=False, server_default="Competitor 1"),
        sa.Column("quoted_on", sa.DateTime),
        sa.Column("from_system", sa.String(32), nullable=False),
        sa.Column("to_system", sa.String(32), nullable=False),
        sa.Column("m3", sa.Float),
        sa.Column("price", sa.Float, nullable=False),
        sa.Column("note", sa.Text),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "hv2_price_snapshots",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("source", sa.String(12), nullable=False, server_default="job"),
        sa.Column("contract_id", sa.BigInteger),
        sa.Column("job_id", sa.Integer),
        sa.Column("group_id", sa.Integer),
        sa.Column("label", sa.String(160), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("price", sa.Float, nullable=False, server_default="0"),
        sa.Column("competitor", sa.Float, nullable=False, server_default="0"),
        sa.Column("competitor_source", sa.String(12), nullable=False, server_default="estimate"),
        sa.Column("rate_card", sa.Float, nullable=False, server_default="0"),
        sa.Column("fuel", sa.Float, nullable=False, server_default="0"),
        sa.Column("rule", sa.String(16), nullable=False, server_default=""),
        sa.Column("data", sa.Text, nullable=False, server_default="{}"),
    )
    op.create_index("ix_hv2_price_snapshots_contract_id", "hv2_price_snapshots", ["contract_id"])
    op.create_index("ix_hv2_price_snapshots_job_id", "hv2_price_snapshots", ["job_id"])
    op.create_index("ix_hv2_price_snapshots_created_at", "hv2_price_snapshots", ["created_at"])
    op.create_table(
        "hv2_credit_ledger",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("group_id", sa.Integer, nullable=False),
        sa.Column("job_ref", sa.String(64)),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("amount", sa.Float, nullable=False, server_default="0"),
        sa.Column("paid", sa.Float),
        sa.Column("fuel_flown", sa.Float),
        sa.Column("fuel_saved", sa.Float),
        sa.Column("paired_quote", sa.Float),
        sa.Column("note", sa.Text),
    )
    op.create_index("ix_hv2_credit_ledger_group_id", "hv2_credit_ledger", ["group_id"])
    op.create_table(
        "hv2_discord_users",
        sa.Column("discord_user_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("discord_name", sa.String(64)),
        sa.Column("character_id", sa.BigInteger),
        sa.Column("character_name", sa.String(64)),
        sa.Column("corporation_id", sa.BigInteger),
        sa.Column("alliance_id", sa.BigInteger),
        sa.Column("linked_at", sa.DateTime),
        sa.Column("quotes_blocked", sa.Boolean, nullable=False, server_default="0"),
        sa.Column("block_message", sa.Text),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_hv2_discord_users_character_id", "hv2_discord_users", ["character_id"])
    with op.batch_alter_table("contract_items") as b:
        b.add_column(sa.Column("is_singleton", sa.Boolean))


def downgrade() -> None:
    with op.batch_alter_table("contract_items") as b:
        b.drop_column("is_singleton")
    for table in TABLES:
        op.drop_table(table)
