"""Add OIDC subject linking column on users for Sprint 3D (Issue #29).

Revision ID: 0018_sprint3d_oidc_and_rfid
Revises: 0017_moodboard_bento_notes_pins_tags
Create Date: 2026-12-17 14:55:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0018_sprint3d_oidc_and_rfid"
down_revision: Union[str, None] = "0017_moodboard_bento_notes_pins_tags"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "oidc_subject" not in user_cols:
            op.add_column(
                "users",
                sa.Column("oidc_subject", sa.String(length=255), nullable=True),
            )
            op.create_index("ix_users_oidc_subject", "users", ["oidc_subject"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        indexes = {idx["name"] for idx in inspector.get_indexes("users")}
        if "ix_users_oidc_subject" in indexes:
            op.drop_index("ix_users_oidc_subject", table_name="users")
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "oidc_subject" in user_cols:
            with op.batch_alter_table("users") as batch_op:
                batch_op.drop_column("oidc_subject")
