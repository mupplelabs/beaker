"""Add project_collaborators table and ensure owner_user_id on projects.

Revision ID: 0008_add_project_collaborators
Revises: 0007_add_location_visual_bbox
Create Date: 2026-12-13 19:35:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0008_add_project_collaborators"
down_revision: Union[str, None] = "0007_add_location_visual_bbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("projects"):
        proj_cols = {col["name"] for col in inspector.get_columns("projects")}
        if "owner_user_id" not in proj_cols:
            op.add_column(
                "projects",
                sa.Column("owner_user_id", sa.Integer(), nullable=False, server_default="1"),
            )
            op.create_index("ix_projects_owner_user_id", "projects", ["owner_user_id"], unique=False)

    if not inspector.has_table("project_collaborators"):
        op.create_table(
            "project_collaborators",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("role", sa.String(length=32), nullable=False, server_default="editor"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("project_id", "user_id", name="uq_project_collaborator"),
        )
        op.create_index(
            "ix_project_collaborators_project_id",
            "project_collaborators",
            ["project_id"],
            unique=False,
        )
        op.create_index(
            "ix_project_collaborators_user_id",
            "project_collaborators",
            ["user_id"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("project_collaborators"):
        op.drop_index("ix_project_collaborators_user_id", table_name="project_collaborators")
        op.drop_index("ix_project_collaborators_project_id", table_name="project_collaborators")
        op.drop_table("project_collaborators")
