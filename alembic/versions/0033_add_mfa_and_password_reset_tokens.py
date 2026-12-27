"""Add TOTP MFA fields to users and password_reset_tokens table.

Revision ID: 0033_add_mfa_and_password_reset_tokens
Revises: 0032_add_item_events
Create Date: 2026-12-27 13:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0033_add_mfa_and_password_reset_tokens"
down_revision: Union[str, None] = "0032_add_item_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "totp_secret" not in user_cols:
            op.add_column("users", sa.Column("totp_secret", sa.String(length=64), nullable=True))
        if "mfa_enabled" not in user_cols:
            op.add_column(
                "users",
                sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            )
        if "mfa_recovery_codes_json" not in user_cols:
            op.add_column("users", sa.Column("mfa_recovery_codes_json", sa.JSON(), nullable=True))

    if not inspector.has_table("password_reset_tokens"):
        op.create_table(
            "password_reset_tokens",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("token_hash", sa.String(length=128), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("used_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_password_reset_tokens_user_id", "password_reset_tokens", ["user_id"])
        op.create_index("ix_password_reset_tokens_token_hash", "password_reset_tokens", ["token_hash"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("password_reset_tokens"):
        op.drop_table("password_reset_tokens")

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        drop_cols = [c for c in ("mfa_recovery_codes_json", "mfa_enabled", "totp_secret") if c in user_cols]
        if drop_cols:
            with op.batch_alter_table("users") as batch_op:
                for col in drop_cols:
                    batch_op.drop_column(col)
