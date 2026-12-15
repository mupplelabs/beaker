"""Add LMWiki tables, SQLite FTS5 document_index, and users.dashboard_layout.

Revision ID: 0010_phase2_wiki_and_dashboard
Revises: 0009_add_project_visibility
Create Date: 2026-12-15 20:15:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0010_phase2_wiki_and_dashboard"
down_revision: Union[str, None] = "0009_add_project_visibility"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "dashboard_layout" not in user_cols:
            op.add_column(
                "users",
                sa.Column("dashboard_layout", sa.JSON(), nullable=True),
            )

    if not inspector.has_table("wiki_pages"):
        op.create_table(
            "wiki_pages",
            sa.Column("slug", sa.String(length=160), primary_key=True, nullable=False),
            sa.Column("title", sa.String(length=240), nullable=False),
            sa.Column(
                "page_type",
                sa.String(length=32),
                nullable=False,
                server_default="circuit_note",
            ),
            sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("linked_item_ids", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("linked_project_ids", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("linked_location_ids", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("sources", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("file_mtime_ns", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_wiki_pages_title", "wiki_pages", ["title"], unique=False)
        op.create_index("ix_wiki_pages_page_type", "wiki_pages", ["page_type"], unique=False)
        op.create_index("ix_wiki_pages_updated_at", "wiki_pages", ["updated_at"], unique=False)

    if not inspector.has_table("wiki_links"):
        op.create_table(
            "wiki_links",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column(
                "source_slug",
                sa.String(length=160),
                sa.ForeignKey("wiki_pages.slug", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("target_type", sa.String(length=24), nullable=False),
            sa.Column("target_id", sa.String(length=160), nullable=False),
        )
        op.create_index("ix_wiki_links_source_slug", "wiki_links", ["source_slug"], unique=False)
        op.create_index("ix_wiki_links_target_type", "wiki_links", ["target_type"], unique=False)
        op.create_index("ix_wiki_links_target_id", "wiki_links", ["target_id"], unique=False)

    if bind.dialect.name == "sqlite":
        op.execute(
            sa.text(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS document_index USING fts5(
                    doc_id UNINDEXED,
                    source_type UNINDEXED,
                    slug UNINDEXED,
                    title,
                    body,
                    tags,
                    tokenize='unicode61'
                )
                """
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if bind.dialect.name == "sqlite":
        op.execute(sa.text("DROP TABLE IF EXISTS document_index"))

    if inspector.has_table("wiki_links"):
        op.drop_table("wiki_links")

    if inspector.has_table("wiki_pages"):
        op.drop_table("wiki_pages")

    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        if "dashboard_layout" in user_cols:
            with op.batch_alter_table("users") as batch_op:
                batch_op.drop_column("dashboard_layout")
