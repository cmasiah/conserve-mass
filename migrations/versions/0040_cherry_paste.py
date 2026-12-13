"""Cherry Repository: stock pasted from a container, kept apart from what ESI reads

Revision ID: 0040_cherry_paste
Revises: 0039_research_rig
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "0040_cherry_paste"
down_revision = "0039_research_rig"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("cherry_assets")}
    if "source" not in cols:
        op.add_column("cherry_assets", sa.Column("source", sa.String(8), nullable=False, server_default="esi"))


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("cherry_assets"):
        return          # 0042 replaced the table and its downgrade doesn't bring it back
    with op.batch_alter_table("cherry_assets") as b:
        b.drop_column("source")
