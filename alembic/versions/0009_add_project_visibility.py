"""Add visibility column to projects table.

Revision ID: 0009_add_project_visibility
Revises: 0008_add_project_collaborators
Create Date: 2026-12-13 23:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0009_add_project_visibility"
down_revision: Union[str, None] = "0008_add_project_collaborators"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("projects"):
        proj_cols = {col["name"] for col in inspector.get_columns("projects")}
        if "visibility" not in proj_cols:
            op.add_column(
                "projects",
                sa.Column("visibility", sa.String(length=16), nullable=False, server_default="private"),
            )
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("projects")}
        if "ix_projects_visibility" not in existing_indexes:
            op.create_index("ix_projects_visibility", "projects", ["visibility"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("projects"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("projects")}
        if "ix_projects_visibility" in existing_indexes:
            op.drop_index("ix_projects_visibility", table_name="projects")
        proj_cols = {col["name"] for col in inspector.get_columns("projects")}
        if "visibility" in proj_cols:
            with op.batch_alter_table("projects") as batch_op:
                batch_op.drop_column("visibility")
