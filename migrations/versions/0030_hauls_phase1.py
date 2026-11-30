"""Hauls redesign: bulk intake marks, job codes, cleared pickups, return links by code,
haul costs per job; drop the automatic return links (guessed from item similarity)

Revision ID: 0030_hauls_phase1
Revises: 0029_jf_hull_pick
Create Date: 2026-11-30
"""
import random

import sqlalchemy as sa
from alembic import op

revision = "0030_hauls_phase1"
down_revision = "0029_jf_hull_pick"
branch_labels = None
depends_on = None

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "haul_mark" not in {c["name"] for c in insp.get_columns("contracts")}:
        op.add_column("contracts", sa.Column("haul_mark", sa.String(12), nullable=True))
    cols = {c["name"] for c in insp.get_columns("bulk_jobs")}
    if "code" not in cols:
        op.add_column("bulk_jobs", sa.Column("code", sa.String(12), nullable=True))
        op.create_index("ix_bulk_jobs_code", "bulk_jobs", ["code"], unique=True)
    if "price_type" not in cols:
        op.add_column("bulk_jobs", sa.Column("price_type", sa.String(8), nullable=True))
    if "bulk_pickups" not in insp.get_table_names():
        op.create_table(
            "bulk_pickups",
            sa.Column("job_id", sa.Integer(), sa.ForeignKey("bulk_jobs.id", ondelete="CASCADE"),
                      primary_key=True),
            sa.Column("location_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("cleared_at", sa.DateTime(), nullable=False),
        )
    if "bulk_returns" not in insp.get_table_names():
        op.create_table(
            "bulk_returns",
            sa.Column("contract_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("job_id", sa.Integer(), sa.ForeignKey("bulk_jobs.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("how", sa.String(8), nullable=False),
            sa.Column("type", sa.String(16)), sa.Column("status", sa.String(24)),
            sa.Column("title", sa.String(256)), sa.Column("assignee_id", sa.BigInteger()),
            sa.Column("price_isk", sa.Float()), sa.Column("date_issued", sa.DateTime()),
            sa.Column("date_completed", sa.DateTime()),
            sa.Column("items_loaded", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("linked_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_bulk_returns_job_id", "bulk_returns", ["job_id"])
        op.create_table(
            "bulk_return_items",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("contract_id", sa.BigInteger(),
                      sa.ForeignKey("bulk_returns.contract_id", ondelete="CASCADE"), nullable=False),
            sa.Column("type_id", sa.Integer(), nullable=False),
            sa.Column("quantity", sa.BigInteger(), nullable=False),
        )
        op.create_index("ix_bulk_return_items_contract_id", "bulk_return_items", ["contract_id"])
    if "bulk_costs" not in insp.get_table_names():
        op.create_table(
            "bulk_costs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("job_id", sa.Integer(), sa.ForeignKey("bulk_jobs.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("at", sa.DateTime(), nullable=False),
            sa.Column("kind", sa.String(8), nullable=False),
            sa.Column("m3", sa.Float(), nullable=False), sa.Column("value", sa.Float(), nullable=False),
            sa.Column("jumps", sa.Integer(), nullable=False),
            sa.Column("fuel_isk", sa.Float(), nullable=False), sa.Column("time_isk", sa.Float(), nullable=False),
            sa.Column("risk_isk", sa.Float(), nullable=False), sa.Column("note", sa.String(256)),
        )
        op.create_index("ix_bulk_costs_job_id", "bulk_costs", ["job_id"])
    # A code for every job.
    used = {r[0] for r in bind.execute(sa.text("SELECT code FROM bulk_jobs WHERE code IS NOT NULL"))}
    for (jid,) in bind.execute(sa.text("SELECT id FROM bulk_jobs WHERE code IS NULL")).fetchall():
        code = None
        while code is None or code in used:
            code = "CM-" + "".join(random.choice(ALPHABET) for _ in range(4))
        used.add(code)
        bind.execute(sa.text("UPDATE bulk_jobs SET code = :c WHERE id = :i"), {"c": code, "i": jid})
    # Unpaid jobs lose their guessed return link (phase 2 links by code or by you).
    bind.execute(sa.text(
        "UPDATE bulk_jobs SET return_contract_id = NULL, return_type = NULL, return_status = NULL, "
        "return_price_isk = NULL WHERE paid_at IS NULL"))


def downgrade() -> None:
    op.drop_table("bulk_costs")
    op.drop_table("bulk_return_items")
    op.drop_table("bulk_returns")
    op.drop_table("bulk_pickups")
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_index("ix_bulk_jobs_code")
        b.drop_column("code")
        b.drop_column("price_type")
    with op.batch_alter_table("contracts") as b:
        b.drop_column("haul_mark")
