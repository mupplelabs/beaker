"""Add owner_user_id and visibility to wiki_pages, create wiki_collaborators, and grant wiki:read.

Revision ID: 0012_add_wiki_visibility_and_collaborators
Revises: 0011_add_wiki_categories
Create Date: 2026-12-16 00:45:00

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0012_add_wiki_visibility_and_collaborators"
down_revision: Union[str, None] = "0011_add_wiki_categories"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("wiki_pages"):
        wiki_cols = {col["name"] for col in inspector.get_columns("wiki_pages")}
        if "owner_user_id" not in wiki_cols:
            op.add_column(
                "wiki_pages",
                sa.Column("owner_user_id", sa.Integer(), nullable=True),
            )
        if "visibility" not in wiki_cols:
            op.add_column(
                "wiki_pages",
                sa.Column(
                    "visibility",
                    sa.String(length=16),
                    nullable=False,
                    server_default="public",
                ),
            )
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("wiki_pages")}
        if "ix_wiki_pages_owner_user_id" not in existing_indexes:
            op.create_index(
                "ix_wiki_pages_owner_user_id",
                "wiki_pages",
                ["owner_user_id"],
                unique=False,
            )
        if "ix_wiki_pages_visibility" not in existing_indexes:
            op.create_index(
                "ix_wiki_pages_visibility",
                "wiki_pages",
                ["visibility"],
                unique=False,
            )

    if not inspector.has_table("wiki_collaborators"):
        op.create_table(
            "wiki_collaborators",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("wiki_page_id", sa.String(length=160), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column(
                "access_level",
                sa.String(length=16),
                nullable=False,
                server_default="editor",
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["wiki_page_id"], ["wiki_pages.slug"]),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("wiki_page_id", "user_id", name="uq_wiki_collaborator"),
        )
        op.create_index(
            "ix_wiki_collaborators_wiki_page_id",
            "wiki_collaborators",
            ["wiki_page_id"],
            unique=False,
        )
        op.create_index(
            "ix_wiki_collaborators_user_id",
            "wiki_collaborators",
            ["user_id"],
            unique=False,
        )

    if inspector.has_table("roles"):
        role_rows = bind.execute(
            sa.text(
                "SELECT id, name, permissions FROM roles WHERE name IN ('guest', 'member', 'maintainer', 'admin')"
            )
        ).fetchall()
        for role_id, _role_name, raw_perms in role_rows:
            if isinstance(raw_perms, list):
                perms = list(raw_perms)
            elif isinstance(raw_perms, str) and raw_perms.strip():
                try:
                    loaded = json.loads(raw_perms)
                    perms = list(loaded) if isinstance(loaded, list) else []
                except Exception:
                    perms = []
            else:
                perms = []
            if "wiki:read" not in perms:
                perms.append("wiki:read")
                bind.execute(
                    sa.text("UPDATE roles SET permissions = :perms WHERE id = :id"),
                    {"perms": json.dumps(perms), "id": role_id},
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("wiki_collaborators"):
        existing_c_idx = {idx["name"] for idx in inspector.get_indexes("wiki_collaborators")}
        if "ix_wiki_collaborators_user_id" in existing_c_idx:
            op.drop_index("ix_wiki_collaborators_user_id", table_name="wiki_collaborators")
        if "ix_wiki_collaborators_wiki_page_id" in existing_c_idx:
            op.drop_index("ix_wiki_collaborators_wiki_page_id", table_name="wiki_collaborators")
        op.drop_table("wiki_collaborators")

    if inspector.has_table("wiki_pages"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("wiki_pages")}
        if "ix_wiki_pages_visibility" in existing_indexes:
            op.drop_index("ix_wiki_pages_visibility", table_name="wiki_pages")
        if "ix_wiki_pages_owner_user_id" in existing_indexes:
            op.drop_index("ix_wiki_pages_owner_user_id", table_name="wiki_pages")
        wiki_cols = {col["name"] for col in inspector.get_columns("wiki_pages")}
        with op.batch_alter_table("wiki_pages") as batch_op:
            if "visibility" in wiki_cols:
                batch_op.drop_column("visibility")
            if "owner_user_id" in wiki_cols:
                batch_op.drop_column("owner_user_id")
