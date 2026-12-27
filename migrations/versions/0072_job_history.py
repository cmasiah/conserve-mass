"""Industry jobs kept after the game stops listing them, with the build each one counts
towards, so a started build has its actual job fees. The jobs listed right now are copied
in, so one that is delivered before the next change to the list is not lost.

Revision ID: 0072_job_history
Revises: 0071_home_depth
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0072_job_history"
down_revision = "0071_home_depth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = sa.inspect(bind).get_table_names()
    if "industry_job_history" in tables:
        return
    op.create_table(
        "industry_job_history",
        sa.Column("job_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("owner_type", sa.String(12), nullable=False),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("installer_id", sa.BigInteger(), nullable=False),
        sa.Column("activity_id", sa.Integer(), nullable=False),
        sa.Column("blueprint_type_id", sa.BigInteger(), nullable=False),
        sa.Column("product_type_id", sa.BigInteger()),
        sa.Column("runs", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("cost", sa.Float()),
        sa.Column("location_id", sa.BigInteger()),
        sa.Column("facility_id", sa.BigInteger()),
        sa.Column("start_date", sa.DateTime(), nullable=False),
        sa.Column("end_date", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("closed_at", sa.DateTime()),
        sa.Column("build_id", sa.String(16)),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False))
    for col in ("owner_id", "installer_id", "product_type_id", "start_date", "build_id"):
        op.create_index(f"ix_industry_job_history_{col}", "industry_job_history", [col])
    if "industry_jobs" in tables:
        bind.execute(sa.text(
            "INSERT INTO industry_job_history (job_id, owner_type, owner_id, installer_id, activity_id,"
            " blueprint_type_id, product_type_id, runs, cost, location_id, facility_id, start_date, end_date,"
            " status, first_seen_at) "
            "SELECT job_id, owner_type, owner_id, installer_id, activity_id, blueprint_type_id, product_type_id,"
            " runs, cost, location_id, facility_id, start_date, end_date, status, last_seen_at FROM industry_jobs"))


def downgrade() -> None:
    op.drop_table("industry_job_history")
