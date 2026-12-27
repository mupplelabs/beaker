"""Add project_tasks table for project todos and planning.

Revision ID: 0034_add_project_tasks
Revises: 0033_add_mfa_and_password_reset_tokens
Create Date: 2026-12-28 00:36:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0034_add_project_tasks"
down_revision: Union[str, None] = "0033_add_mfa_and_password_reset_tokens"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("project_tasks"):
        op.create_table(
            "project_tasks",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column(
                "bom_item_id",
                sa.Integer(),
                sa.ForeignKey("project_bom_items.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="todo"),
            sa.Column("priority", sa.String(length=16), nullable=False, server_default="medium"),
            sa.Column("milestone", sa.String(length=120), nullable=True),
            sa.Column("due_date", sa.DateTime(), nullable=True),
            sa.Column(
                "assignee_user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_project_tasks_project_id", "project_tasks", ["project_id"])
        op.create_index("ix_project_tasks_bom_item_id", "project_tasks", ["bom_item_id"])
        op.create_index("ix_project_tasks_status", "project_tasks", ["status"])
        op.create_index("ix_project_tasks_priority", "project_tasks", ["priority"])
        op.create_index("ix_project_tasks_milestone", "project_tasks", ["milestone"])
        op.create_index("ix_project_tasks_due_date", "project_tasks", ["due_date"])
        op.create_index("ix_project_tasks_assignee_user_id", "project_tasks", ["assignee_user_id"])
        op.create_index("ix_project_tasks_sort_order", "project_tasks", ["sort_order"])
        op.create_index("ix_project_tasks_created_at", "project_tasks", ["created_at"])
        op.create_index("ix_project_tasks_completed_at", "project_tasks", ["completed_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("project_tasks"):
        op.drop_table("project_tasks")
