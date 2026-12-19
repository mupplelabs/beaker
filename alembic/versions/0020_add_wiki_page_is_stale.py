"""Add is_stale flag to wiki_pages for missing markdown files.

Revision ID: 0020_add_wiki_page_is_stale
Revises: 0019_add_assistant_messages
Create Date: 2026-12-19 16:55:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0020_add_wiki_page_is_stale"
down_revision: Union[str, None] = "0019_add_assistant_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("wiki_pages"):
        wiki_cols = {col["name"] for col in inspector.get_columns("wiki_pages")}
        if "is_stale" not in wiki_cols:
            op.add_column(
                "wiki_pages",
                sa.Column(
                    "is_stale",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("wiki_pages")}
        if "ix_wiki_pages_is_stale" not in existing_indexes:
            op.create_index(
                "ix_wiki_pages_is_stale",
                "wiki_pages",
                ["is_stale"],
                unique=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("wiki_pages"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("wiki_pages")}
        if "ix_wiki_pages_is_stale" in existing_indexes:
            op.drop_index("ix_wiki_pages_is_stale", table_name="wiki_pages")
        wiki_cols = {col["name"] for col in inspector.get_columns("wiki_pages")}
        if "is_stale" in wiki_cols:
            op.drop_column("wiki_pages", "is_stale")
