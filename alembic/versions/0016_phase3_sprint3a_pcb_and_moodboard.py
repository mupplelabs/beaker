"""Add Sprint 3A tables: pcb_analyses, project_assets, project_links, and project_snapshots.

Revision ID: 0016_phase3_sprint3a_pcb_and_moodboard
Revises: 0015_add_user_avatar_color
Create Date: 2026-12-16 18:05:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0016_phase3_sprint3a_pcb_and_moodboard"
down_revision: Union[str, None] = "0015_add_user_avatar_color"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("pcb_analyses"):
        op.create_table(
            "pcb_analyses",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False, server_default="Untitled PCB Analysis"),
            sa.Column("board_revision", sa.String(length=80), nullable=True),
            sa.Column("board_summary", sa.Text(), nullable=True),
            sa.Column("owner_user_id", sa.Integer(), nullable=False),
            sa.Column("project_id", sa.Integer(), nullable=True),
            sa.Column("item_id", sa.Integer(), nullable=True),
            sa.Column("image_path", sa.String(length=512), nullable=True),
            sa.Column("components_json", sa.JSON(), nullable=False),
            sa.Column("silkscreen_markers_json", sa.JSON(), nullable=False),
            sa.Column("trace_overlays_json", sa.JSON(), nullable=False),
            sa.Column("notes_md", sa.Text(), nullable=True),
            sa.Column("analysis_source", sa.String(length=32), nullable=False, server_default="vision_llm"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"]),
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
            sa.ForeignKeyConstraint(["item_id"], ["items.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_pcb_analyses_title", "pcb_analyses", ["title"])
        op.create_index("ix_pcb_analyses_owner_user_id", "pcb_analyses", ["owner_user_id"])
        op.create_index("ix_pcb_analyses_project_id", "pcb_analyses", ["project_id"])
        op.create_index("ix_pcb_analyses_item_id", "pcb_analyses", ["item_id"])
        op.create_index("ix_pcb_analyses_created_at", "pcb_analyses", ["created_at"])

    if not inspector.has_table("project_assets"):
        op.create_table(
            "project_assets",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("asset_kind", sa.String(length=32), nullable=False, server_default="file"),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("caption", sa.Text(), nullable=True),
            sa.Column("filename", sa.String(length=255), nullable=False),
            sa.Column("stored_rel_path", sa.String(length=512), nullable=False),
            sa.Column("mime_type", sa.String(length=120), nullable=False, server_default="application/octet-stream"),
            sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("uploaded_by_user_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
            sa.ForeignKeyConstraint(["uploaded_by_user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_project_assets_project_id", "project_assets", ["project_id"])
        op.create_index("ix_project_assets_asset_kind", "project_assets", ["asset_kind"])
        op.create_index("ix_project_assets_sort_order", "project_assets", ["sort_order"])
        op.create_index("ix_project_assets_created_at", "project_assets", ["created_at"])

    if not inspector.has_table("project_links"):
        op.create_table(
            "project_links",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("url", sa.String(length=1024), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False, server_default="reference"),
            sa.Column("description", sa.String(length=500), nullable=True),
            sa.Column("pcb_analysis_id", sa.Integer(), nullable=True),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("created_by_user_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
            sa.ForeignKeyConstraint(["pcb_analysis_id"], ["pcb_analyses.id"]),
            sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_project_links_project_id", "project_links", ["project_id"])
        op.create_index("ix_project_links_category", "project_links", ["category"])
        op.create_index("ix_project_links_pcb_analysis_id", "project_links", ["pcb_analysis_id"])
        op.create_index("ix_project_links_sort_order", "project_links", ["sort_order"])

    if not inspector.has_table("project_snapshots"):
        op.create_table(
            "project_snapshots",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("version_tag", sa.String(length=64), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("bom_snapshot_json", sa.JSON(), nullable=False),
            sa.Column("assets_snapshot_json", sa.JSON(), nullable=False),
            sa.Column("created_by_user_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
            sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_project_snapshots_project_id", "project_snapshots", ["project_id"])
        op.create_index("ix_project_snapshots_version_tag", "project_snapshots", ["version_tag"])
        op.create_index("ix_project_snapshots_created_at", "project_snapshots", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("project_snapshots"):
        op.drop_table("project_snapshots")
    if inspector.has_table("project_links"):
        op.drop_table("project_links")
    if inspector.has_table("project_assets"):
        op.drop_table("project_assets")
    if inspector.has_table("pcb_analyses"):
        op.drop_table("pcb_analyses")
