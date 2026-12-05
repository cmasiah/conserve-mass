"""Cherry Repository: another corp's blueprint copies and hangar stock, in their own tables

Revision ID: 0038_cherry
Revises: 0037_mfg_owner
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "0038_cherry"
down_revision = "0037_mfg_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "cherry_blueprints" not in tables:
        op.create_table(
            "cherry_blueprints",
            sa.Column("item_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("type_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("quantity", sa.Integer(), nullable=False),
            sa.Column("material_efficiency", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("time_efficiency", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("runs", sa.Integer(), nullable=False, server_default="-1"),
            sa.Column("division", sa.Integer()),
            sa.Column("place", sa.String(200), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(timezone=True)))
    if "cherry_assets" not in tables:
        op.create_table(
            "cherry_assets",
            sa.Column("item_id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("type_id", sa.BigInteger(), nullable=False, index=True),
            sa.Column("quantity", sa.BigInteger(), nullable=False),
            sa.Column("division", sa.Integer()),
            sa.Column("place", sa.String(200), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_table("cherry_assets")
    op.drop_table("cherry_blueprints")
