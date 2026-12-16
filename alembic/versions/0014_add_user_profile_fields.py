"""Add optional user profile fields (bio, avatar_type, avatar_value, theme_preference) for Phase 2 Sprint 2F.

Revision ID: 0014_add_user_profile_fields
Revises: 0013_add_location_hierarchy_type
Create Date: 2026-12-16 09:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0014_add_user_profile_fields"
down_revision: Union[str, None] = "0013_add_location_hierarchy_type"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "bio" not in user_cols:
            op.add_column(
                "users",
                sa.Column("bio", sa.String(length=500), nullable=True),
            )
        if "avatar_type" not in user_cols:
            op.add_column(
                "users",
                sa.Column(
                    "avatar_type",
                    sa.String(length=24),
                    nullable=False,
                    server_default="initials",
                ),
            )
        if "avatar_value" not in user_cols:
            op.add_column(
                "users",
                sa.Column("avatar_value", sa.String(length=255), nullable=True),
            )
        if "theme_preference" not in user_cols:
            op.add_column(
                "users",
                sa.Column("theme_preference", sa.String(length=64), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        drop_targets = [
            col_name
            for col_name in ("theme_preference", "avatar_value", "avatar_type", "bio")
            if col_name in user_cols
        ]
        if drop_targets:
            with op.batch_alter_table("users") as batch_op:
                for col_name in drop_targets:
                    batch_op.drop_column(col_name)
