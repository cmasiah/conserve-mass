"""Accounts (one per person, with a main character); builds and tasks belong to an account

Revision ID: 0037_mfg_owner
Revises: 0036_pickups_auto
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = "0037_mfg_owner"
down_revision = "0036_pickups_auto"
branch_labels = None
depends_on = None


def _cols(t):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(t)}


def upgrade() -> None:
    import uuid
    if "accounts" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table("accounts", sa.Column("id", sa.String(36), primary_key=True),
                        sa.Column("main_character_id", sa.BigInteger()),
                        sa.Column("created_at", sa.DateTime(timezone=True)))
    if "account_id" not in _cols("characters"):
        with op.batch_alter_table("characters") as b:
            b.add_column(sa.Column("account_id", sa.String(36), nullable=True))
            b.create_index("ix_characters_account_id", ["account_id"])
        # Everyone linked so far is one person: the admin (or the oldest character) is the main.
        row = op.get_bind().execute(sa.text(
            "SELECT character_id FROM characters ORDER BY is_admin DESC, created_at, character_id LIMIT 1")).fetchone()
        if row:
            aid = str(uuid.uuid4())
            op.get_bind().execute(sa.text("INSERT INTO accounts (id, main_character_id, created_at) "
                                          "VALUES (:i, :m, CURRENT_TIMESTAMP)"), {"i": aid, "m": row[0]})
            op.get_bind().execute(sa.text("UPDATE characters SET account_id = :i"), {"i": aid})
    if "owner_id" not in _cols("mfg_projects"):
        with op.batch_alter_table("mfg_projects") as b:
            b.add_column(sa.Column("owner_id", sa.String(36), nullable=False, server_default=""))
            b.create_index("ix_mfg_projects_owner_id", ["owner_id"])
    c = _cols("mfg_tasks")
    if "owner_id" not in c:
        with op.batch_alter_table("mfg_tasks") as b:
            b.add_column(sa.Column("owner_id", sa.String(36), nullable=False, server_default=""))
            b.add_column(sa.Column("project_id", sa.Integer(), nullable=True))
            b.create_index("ix_mfg_tasks_owner_id", ["owner_id"])
            b.create_index("ix_mfg_tasks_project_id", ["project_id"])
            b.create_index("ix_mfg_tasks_status", ["status"])
        op.execute("UPDATE mfg_tasks SET project_id = (SELECT p.id FROM mfg_projects p "
                   "WHERE p.name = mfg_tasks.project AND p.is_draft = 0 ORDER BY p.id LIMIT 1) "
                   "WHERE project != ''")


def downgrade() -> None:
    with op.batch_alter_table("mfg_tasks") as b:
        b.drop_index("ix_mfg_tasks_status")
        b.drop_index("ix_mfg_tasks_project_id")
        b.drop_index("ix_mfg_tasks_owner_id")
        b.drop_column("project_id")
        b.drop_column("owner_id")
    with op.batch_alter_table("mfg_projects") as b:
        b.drop_index("ix_mfg_projects_owner_id")
        b.drop_column("owner_id")
    with op.batch_alter_table("characters") as b:
        b.drop_index("ix_characters_account_id")
        b.drop_column("account_id")
    op.drop_table("accounts")
