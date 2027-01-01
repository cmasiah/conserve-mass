"""Planets played forward: a colony's routes and links, its forecast, what each visit really
gave beside what was forecast, and every planet's number and size.

Revision ID: 0081_pi_forecast
Revises: 0080_pi_days
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op

revision = "0081_pi_forecast"
down_revision = "0080_pi_days"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = insp.get_table_names()
    have = {c["name"] for c in insp.get_columns("pi_colonies")}
    for name in ("layout", "forecast"):
        if name not in have:
            op.add_column("pi_colonies", sa.Column(name, sa.Text(), nullable=False, server_default=""))
    if "pi_visits" not in tables:
        op.create_table(
            "pi_visits",
            sa.Column("character_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("planet_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("seen_at", sa.DateTime(), primary_key=True),
            sa.Column("before_at", sa.DateTime(), nullable=False),
            sa.Column("type_id", sa.Integer(), nullable=False),
            sa.Column("had", sa.Float(), nullable=False),
            sa.Column("forecast", sa.Float(), nullable=False),
            sa.Column("remained", sa.Float(), nullable=False),
            sa.Column("made", sa.Float(), nullable=True),
            sa.Column("rate", sa.Float(), nullable=True),
            sa.Column("closed", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if "sde_planets" not in tables:
        op.create_table(
            "sde_planets",
            sa.Column("planet_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("number", sa.Integer(), nullable=False),
            sa.Column("radius", sa.Float(), nullable=True),
        )
    # Read every colony once more: the routes were not kept before.
    op.execute("DELETE FROM sync_state WHERE key LIKE 'planets:%'")


def downgrade() -> None:
    op.drop_table("sde_planets")
    op.drop_table("pi_visits")
    with op.batch_alter_table("pi_colonies") as t:
        t.drop_column("forecast")
        t.drop_column("layout")
