"""Add ai_usage_logs table for LLM token and latency telemetry.

Revision ID: 0003_add_ai_usage_logs
Revises: 0002_add_system_settings
Create Date: 2026-12-03 17:15:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_add_ai_usage_logs"
down_revision: Union[str, None] = "0002_add_system_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("ai_usage_logs"):
        op.create_table(
            "ai_usage_logs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("job_id", sa.String(length=64), nullable=True),
            sa.Column("provider", sa.String(length=64), nullable=False),
            sa.Column("model", sa.String(length=160), nullable=False),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("ai_usage_logs")}
    if "ix_ai_usage_logs_job_id" not in existing_indexes:
        op.create_index("ix_ai_usage_logs_job_id", "ai_usage_logs", ["job_id"], unique=False)
    if "ix_ai_usage_logs_provider" not in existing_indexes:
        op.create_index("ix_ai_usage_logs_provider", "ai_usage_logs", ["provider"], unique=False)
    if "ix_ai_usage_logs_created_at" not in existing_indexes:
        op.create_index("ix_ai_usage_logs_created_at", "ai_usage_logs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_ai_usage_logs_created_at", table_name="ai_usage_logs")
    op.drop_index("ix_ai_usage_logs_provider", table_name="ai_usage_logs")
    op.drop_index("ix_ai_usage_logs_job_id", table_name="ai_usage_logs")
    op.drop_table("ai_usage_logs")
