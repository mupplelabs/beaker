"""Add optional avatar_color column on users for SVG preset and uploaded SVG accent tinting.

Revision ID: 0015_add_user_avatar_color
Revises: 0014_add_user_profile_fields
Create Date: 2026-12-16 10:35:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0015_add_user_avatar_color"
down_revision: Union[str, None] = "0014_add_user_profile_fields"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "avatar_color" not in user_cols:
            op.add_column(
                "users",
                sa.Column("avatar_color", sa.String(length=16), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "avatar_color" in user_cols:
            with op.batch_alter_table("users") as batch_op:
                batch_op.drop_column("avatar_color")
