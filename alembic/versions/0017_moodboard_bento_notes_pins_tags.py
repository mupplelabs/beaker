"""Add Bento Moodboard pins, tags, and project_moodboard_notes (sticky notes & palettes).

Revision ID: 0017_moodboard_bento_notes_pins_tags
Revises: 0016_phase3_sprint3a_pcb_and_moodboard
Create Date: 2026-12-16 23:15:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0017_moodboard_bento_notes_pins_tags"
down_revision: Union[str, None] = "0016_phase3_sprint3a_pcb_and_moodboard"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("project_assets"):
        asset_cols = {col["name"] for col in inspector.get_columns("project_assets")}
        if "is_pinned" not in asset_cols:
            op.add_column(
                "project_assets",
                sa.Column("is_pinned", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            )
            op.create_index("ix_project_assets_is_pinned", "project_assets", ["is_pinned"])
        if "tags" not in asset_cols:
            op.add_column(
                "project_assets",
                sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"),
            )

    if inspector.has_table("project_links"):
        link_cols = {col["name"] for col in inspector.get_columns("project_links")}
        if "is_pinned" not in link_cols:
            op.add_column(
                "project_links",
                sa.Column("is_pinned", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            )
            op.create_index("ix_project_links_is_pinned", "project_links", ["is_pinned"])
        if "tags" not in link_cols:
            op.add_column(
                "project_links",
                sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"),
            )

    if not inspector.has_table("project_moodboard_notes"):
        op.create_table(
            "project_moodboard_notes",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("note_kind", sa.String(length=32), nullable=False, server_default="sticky_note"),
            sa.Column("title", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("body", sa.Text(), nullable=True),
            sa.Column("swatches_json", sa.JSON(), nullable=False),
            sa.Column("tags", sa.JSON(), nullable=False),
            sa.Column("is_pinned", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("created_by_user_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
            sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_project_moodboard_notes_project_id", "project_moodboard_notes", ["project_id"])
        op.create_index("ix_project_moodboard_notes_note_kind", "project_moodboard_notes", ["note_kind"])
        op.create_index("ix_project_moodboard_notes_is_pinned", "project_moodboard_notes", ["is_pinned"])
        op.create_index("ix_project_moodboard_notes_sort_order", "project_moodboard_notes", ["sort_order"])
        op.create_index("ix_project_moodboard_notes_created_at", "project_moodboard_notes", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("project_moodboard_notes"):
        op.drop_table("project_moodboard_notes")
