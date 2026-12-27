"""Add overdue_notified_at to project_tasks.

Revision ID: 0035_add_project_task_overdue_notified_at
Revises: 0034_add_project_tasks
Create Date: 2026-12-28 00:52:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0035_add_project_task_overdue_notified_at"
down_revision: Union[str, None] = "0034_add_project_tasks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("project_tasks"):
        cols = {col["name"] for col in inspector.get_columns("project_tasks")}
        if "overdue_notified_at" not in cols:
            op.add_column("project_tasks", sa.Column("overdue_notified_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("project_tasks"):
        cols = {col["name"] for col in inspector.get_columns("project_tasks")}
        if "overdue_notified_at" in cols:
            op.drop_column("project_tasks", "overdue_notified_at")
