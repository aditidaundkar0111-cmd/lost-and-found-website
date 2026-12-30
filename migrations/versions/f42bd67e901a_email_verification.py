"""Add email verification state and token storage.

Revision ID: f42bd67e901a
Revises: e5a7c9d31f42
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa


revision = "f42bd67e901a"
down_revision = "e5a7c9d31f42"
branch_labels = None
depends_on = None


def upgrade():
    # Existing accounts remain usable; the application explicitly creates new
    # registrations with email_verified=False.
    op.add_column(
        "users",
        sa.Column("email_verified", sa.Boolean(), nullable=True),
    )
    op.execute(sa.text("UPDATE users SET email_verified = 1"))
    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column(
            "email_verified",
            existing_type=sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        )

    op.create_table(
        "email_verification_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        "ix_email_verification_tokens_user_id",
        "email_verification_tokens",
        ["user_id"],
        unique=False,
    )


def downgrade():
    op.drop_index("ix_email_verification_tokens_user_id", table_name="email_verification_tokens")
    op.drop_table("email_verification_tokens")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("email_verified")
