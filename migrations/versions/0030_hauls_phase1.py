"""Hauls redesign, phase 1: bulk intake marks, job codes, cleared pickups; drop the
automatic return links (they were guessed from item similarity and could be wrong)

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
    op.drop_table("bulk_pickups")
    with op.batch_alter_table("bulk_jobs") as b:
        b.drop_index("ix_bulk_jobs_code")
        b.drop_column("code")
        b.drop_column("price_type")
    with op.batch_alter_table("contracts") as b:
        b.drop_column("haul_mark")
