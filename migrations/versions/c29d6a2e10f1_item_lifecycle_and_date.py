"""Add item date and complete the item lifecycle.

Revision ID: c29d6a2e10f1
Revises: b8fae49f501c
"""
from alembic import op
import sqlalchemy as sa


revision = "c29d6a2e10f1"
down_revision = "b8fae49f501c"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("items", sa.Column("item_date", sa.Date(), nullable=True))
    op.execute("UPDATE items SET status = 'approved' WHERE status = 'active'")


def downgrade():
    op.execute("UPDATE items SET status = 'active' WHERE status = 'approved'")
    op.drop_column("items", "item_date")
