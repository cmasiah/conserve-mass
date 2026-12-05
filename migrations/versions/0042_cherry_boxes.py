"""Cherry Repository rebuilt around pasted containers: boxes + items, ESI link retired

Revision ID: 0042_cherry_boxes
Revises: 0041_wallet_history
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0042_cherry_boxes"
down_revision = "0041_wallet_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    op.create_table(
        "cherry_boxes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False, unique=True),
        sa.Column("pasted_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "cherry_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("box_id", sa.Integer, sa.ForeignKey("cherry_boxes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("type_id", sa.BigInteger, nullable=False),
        sa.Column("quantity", sa.BigInteger, nullable=False),
        sa.Column("kind", sa.String(4), nullable=False, server_default="item"),
    )
    op.create_index("ix_cherry_items_box_id", "cherry_items", ["box_id"])
    op.create_index("ix_cherry_items_type_id", "cherry_items", ["type_id"])
    if "cherry_assets" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("cherry_assets")}
        if "source" in cols:
            rows = bind.execute(sa.text(
                "SELECT place, type_id, quantity, updated_at FROM cherry_assets WHERE source = 'paste'")).all()
            ids: dict[str, int] = {}
            for place, type_id, qty, at in rows:
                if place not in ids:
                    bind.execute(sa.text("INSERT INTO cherry_boxes (name, pasted_at, created_at) VALUES (:n, :a, :a)"),
                                 {"n": place, "a": at})
                    ids[place] = bind.execute(sa.text("SELECT id FROM cherry_boxes WHERE name = :n"), {"n": place}).scalar()
                bind.execute(sa.text("INSERT INTO cherry_items (box_id, type_id, quantity, kind) VALUES (:b, :t, :q, 'item')"),
                             {"b": ids[place], "t": type_id, "q": qty})
        op.drop_table("cherry_assets")
    if "cherry_blueprints" in insp.get_table_names():
        op.drop_table("cherry_blueprints")
    bind.execute(sa.text("DELETE FROM settings WHERE key IN ('cherry:character_id', 'cherry:status', 'cherry:divisions') "
                         "OR key LIKE 'cherry:divname:%'"))
    bind.execute(sa.text("DELETE FROM sync_state WHERE key LIKE 'cherry:%'"))


def downgrade() -> None:
    op.drop_table("cherry_items")
    op.drop_table("cherry_boxes")
