"""Customer delivery alerts: an opt-out switch per Discord account, and a queue of the
private messages the bot sends customers (apart from the owner's own alerts).

Revision ID: 0057_customer_alerts
Revises: 0056_contract_job_fk
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op


revision = "0057_customer_alerts"
down_revision = "0056_contract_job_fk"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hv2_discord_users") as b:
        b.add_column(sa.Column("delivery_alerts", sa.Boolean(), nullable=False, server_default="1"))
    op.create_table(
        "hv2_customer_dms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("ref", sa.String(64), nullable=False, unique=True),
        sa.Column("discord_user_id", sa.BigInteger(), nullable=False, index=True),
        sa.Column("title", sa.String(256), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending", index=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("sent_at", sa.DateTime()),
    )


def downgrade() -> None:
    op.drop_table("hv2_customer_dms")
    with op.batch_alter_table("hv2_discord_users") as b:
        b.drop_column("delivery_alerts")
