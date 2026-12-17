"""Add assistant_messages table for per-user Ask Beaker chat history persistence.

Revision ID: 0019_add_assistant_messages
Revises: 0018_sprint3d_oidc_and_rfid
Create Date: 2026-12-17 18:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0019_add_assistant_messages"
down_revision: Union[str, None] = "0018_sprint3d_oidc_and_rfid"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("assistant_messages"):
        op.create_table(
            "assistant_messages",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=True),
            sa.Column("role", sa.String(length=24), nullable=False),
            sa.Column("content", sa.Text(), nullable=False, server_default=""),
            sa.Column("tool_calls_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        )

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("assistant_messages")}
    if "ix_assistant_messages_user_id" not in existing_indexes:
        op.create_index("ix_assistant_messages_user_id", "assistant_messages", ["user_id"])
    if "ix_assistant_messages_role" not in existing_indexes:
        op.create_index("ix_assistant_messages_role", "assistant_messages", ["role"])
    if "ix_assistant_messages_created_at" not in existing_indexes:
        op.create_index("ix_assistant_messages_created_at", "assistant_messages", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("assistant_messages"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("assistant_messages")}
        for idx_name in (
            "ix_assistant_messages_created_at",
            "ix_assistant_messages_role",
            "ix_assistant_messages_user_id",
        ):
            if idx_name in existing_indexes:
                op.drop_index(idx_name, table_name="assistant_messages")
        op.drop_table("assistant_messages")
