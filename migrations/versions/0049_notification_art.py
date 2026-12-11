"""Discord DMs with pictures: a thumbnail and a large image per notification

Revision ID: 0049_notification_art
Revises: 0048_pi_samples
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from alembic import op


revision = "0049_notification_art"
down_revision = "0048_pi_samples"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("notifications") as b:
        b.add_column(sa.Column("thumb", sa.String(300)))
        b.add_column(sa.Column("image", sa.String(300)))
        b.add_column(sa.Column("author_id", sa.BigInteger))


def downgrade() -> None:
    with op.batch_alter_table("notifications") as b:
        b.drop_column("author_id")
        b.drop_column("image")
        b.drop_column("thumb")
