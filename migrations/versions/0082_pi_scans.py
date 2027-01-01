"""Planet scans: how dense each raw is on every planet of your scan sheets, and its customs tax.

Revision ID: 0082_pi_scans
Revises: 0081_pi_forecast
Create Date: 2027-01-01
"""
import sqlalchemy as sa
from alembic import op

revision = "0082_pi_scans"
down_revision = "0081_pi_forecast"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "pi_scans" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "pi_scans",
        sa.Column("system_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("number", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("sheet", sa.String(100), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("tax", sa.Float(), nullable=True),
        sa.Column("owner", sa.String(64), nullable=False, server_default=""),
        sa.Column("density", sa.Text(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_table("pi_scans")
