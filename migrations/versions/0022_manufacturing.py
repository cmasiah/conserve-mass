"""Manufacturing: static blueprint data, cost indices, adjusted prices, build structures,
projects; locations.type_id (which structures are Engineering Complexes / Refineries)

Revision ID: 0022_manufacturing
Revises: 0021_place_targets
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0022_manufacturing"
down_revision = "0021_place_targets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "type_id" not in {c["name"] for c in insp.get_columns("locations")}:
        op.add_column("locations", sa.Column("type_id", sa.BigInteger(), nullable=True))
    # Structures named before their type was kept: look them up again (cheap, capped).
    op.execute("UPDATE locations SET resolved_at = NULL WHERE kind = 'structure' AND type_id IS NULL")
    B, I, F, S, T = sa.BigInteger, sa.Integer, sa.Float, sa.String, sa.Text
    if "sde_types" not in tables:
        op.create_table("sde_types",
                        sa.Column("type_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("name", S(160), nullable=False),
                        sa.Column("group_id", I(), nullable=False),
                        sa.Column("category_id", I()), sa.Column("volume", F()),
                        sa.Column("packaged_volume", F()),
                        sa.Column("portion_size", I(), nullable=False, server_default="1"),
                        sa.Column("meta_group_id", I()), sa.Column("tech_level", I()),
                        sa.Column("market_group_id", I()),
                        sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.true()))
        op.create_index("ix_sde_types_name", "sde_types", ["name"])
        op.create_index("ix_sde_types_group_id", "sde_types", ["group_id"])
    if "sde_groups" not in tables:
        op.create_table("sde_groups", sa.Column("group_id", I(), primary_key=True, autoincrement=False),
                        sa.Column("name", S(120), nullable=False), sa.Column("category_id", I(), nullable=False))
    if "sde_categories" not in tables:
        op.create_table("sde_categories", sa.Column("category_id", I(), primary_key=True, autoincrement=False),
                        sa.Column("name", S(120), nullable=False))
    if "sde_blueprints" not in tables:
        op.create_table("sde_blueprints",
                        sa.Column("blueprint_type_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("max_runs", I(), nullable=False))
    if "sde_activities" not in tables:
        op.create_table("sde_activities",
                        sa.Column("blueprint_type_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("activity", S(20), primary_key=True),
                        sa.Column("time", I(), nullable=False, server_default="0"))
    for name in ("sde_materials", "sde_products"):
        if name not in tables:
            cols = [sa.Column("blueprint_type_id", B(), primary_key=True, autoincrement=False),
                    sa.Column("activity", S(20), primary_key=True),
                    sa.Column("type_id", B(), primary_key=True, autoincrement=False),
                    sa.Column("quantity", B(), nullable=False)]
            if name == "sde_products":
                cols.append(sa.Column("probability", F()))
            op.create_table(name, *cols)
            if name == "sde_products":
                op.create_index("ix_sde_products_type_id", "sde_products", ["type_id"])
    if "sde_skills" not in tables:
        op.create_table("sde_skills",
                        sa.Column("blueprint_type_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("activity", S(20), primary_key=True),
                        sa.Column("skill_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("level", I(), nullable=False))
    if "sde_decryptors" not in tables:
        op.create_table("sde_decryptors",
                        sa.Column("type_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("name", S(120), nullable=False),
                        sa.Column("probability", F(), nullable=False, server_default="1"),
                        sa.Column("me", I(), nullable=False, server_default="0"),
                        sa.Column("te", I(), nullable=False, server_default="0"),
                        sa.Column("runs", I(), nullable=False, server_default="0"))
    if "cost_indices" not in tables:
        op.create_table("cost_indices",
                        sa.Column("system_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("activity", S(40), primary_key=True),
                        sa.Column("cost_index", F(), nullable=False),
                        sa.Column("updated_at", sa.DateTime(), nullable=False))
    if "adjusted_prices" not in tables:
        op.create_table("adjusted_prices",
                        sa.Column("type_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("adjusted", F()), sa.Column("average", F()),
                        sa.Column("updated_at", sa.DateTime(), nullable=False))
    if "mfg_structures" not in tables:
        op.create_table("mfg_structures",
                        sa.Column("structure_id", B(), primary_key=True, autoincrement=False),
                        sa.Column("name", S(160), nullable=False), sa.Column("type_id", B()),
                        sa.Column("system_id", B()),
                        sa.Column("tax", F(), nullable=False, server_default="0"),
                        sa.Column("me_rig", S(4), nullable=False, server_default="t2"),
                        sa.Column("te_rig", S(4), nullable=False, server_default="t2"),
                        sa.Column("rig_families", T(), nullable=False, server_default=""),
                        sa.Column("pinned_manufacturing", sa.Boolean(), nullable=False, server_default=sa.false()),
                        sa.Column("pinned_reaction", sa.Boolean(), nullable=False, server_default=sa.false()),
                        sa.Column("added_by_hand", sa.Boolean(), nullable=False, server_default=sa.false()),
                        sa.Column("created_at", sa.DateTime(), nullable=False))
        op.create_index("ix_mfg_structures_system_id", "mfg_structures", ["system_id"])
    if "mfg_projects" not in tables:
        op.create_table("mfg_projects",
                        sa.Column("id", I(), primary_key=True),
                        sa.Column("name", S(120), nullable=False),
                        sa.Column("description", T(), nullable=False, server_default=""),
                        sa.Column("data", T(), nullable=False, server_default="{}"),
                        sa.Column("is_draft", sa.Boolean(), nullable=False, server_default=sa.false()),
                        sa.Column("created_at", sa.DateTime(), nullable=False),
                        sa.Column("updated_at", sa.DateTime(), nullable=False))


def downgrade() -> None:
    pass
