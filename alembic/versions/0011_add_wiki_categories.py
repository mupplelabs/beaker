"""Add WikiCategory table, seed 5 system wiki categories, and add wiki RBAC permissions.

Revision ID: 0011_add_wiki_categories
Revises: 0010_phase2_wiki_and_dashboard
Create Date: 2026-12-16 00:10:00

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0011_add_wiki_categories"
down_revision: Union[str, None] = "0010_phase2_wiki_and_dashboard"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SYSTEM_WIKI_CATEGORIES: tuple[tuple[str, str, str, int], ...] = (
    ("general", "Allgemein", "General", 10),
    ("circuit_note", "Schaltungsnotiz", "Circuit Note", 20),
    ("repair_log", "Reparaturprotokoll", "Repair Log", 30),
    ("guide", "Anleitung", "Guide", 40),
    ("reference", "Referenz", "Reference", 50),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("wiki_categories"):
        op.create_table(
            "wiki_categories",
            sa.Column("slug", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("name_de", sa.String(length=120), nullable=False),
            sa.Column("name_en", sa.String(length=120), nullable=False),
            sa.Column(
                "is_system",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "sort_order",
                sa.Integer(),
                nullable=False,
                server_default="100",
            ),
            sa.Column(
                "created_by_user_id",
                sa.Integer(),
                sa.ForeignKey("users.id"),
                nullable=True,
            ),
        )
        op.create_index(
            "ix_wiki_categories_sort_order",
            "wiki_categories",
            ["sort_order"],
            unique=False,
        )
        op.create_index(
            "ix_wiki_categories_created_by_user_id",
            "wiki_categories",
            ["created_by_user_id"],
            unique=False,
        )

    existing_slugs = {
        str(row[0])
        for row in bind.execute(sa.text("SELECT slug FROM wiki_categories")).fetchall()
    }
    for slug, name_de, name_en, sort_order in SYSTEM_WIKI_CATEGORIES:
        if slug not in existing_slugs:
            bind.execute(
                sa.text(
                    """
                    INSERT INTO wiki_categories (slug, name_de, name_en, is_system, sort_order, created_by_user_id)
                    VALUES (:slug, :name_de, :name_en, :is_system, :sort_order, NULL)
                    """
                ),
                {
                    "slug": slug,
                    "name_de": name_de,
                    "name_en": name_en,
                    "is_system": True,
                    "sort_order": sort_order,
                },
            )
            existing_slugs.add(slug)

    if inspector.has_table("wiki_pages"):
        rows = bind.execute(sa.text("SELECT slug, page_type FROM wiki_pages")).fetchall()
        for page_slug, page_type in rows:
            pt = str(page_type or "").strip().lower()
            if not pt or pt not in existing_slugs:
                bind.execute(
                    sa.text("UPDATE wiki_pages SET page_type = 'general' WHERE slug = :slug"),
                    {"slug": page_slug},
                )

    if inspector.has_table("roles"):
        role_rows = bind.execute(
            sa.text("SELECT id, name, permissions FROM roles WHERE name IN ('member', 'maintainer', 'admin')")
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
            changed = False
            for perm in ("wiki:write", "wiki:manage_categories"):
                if perm not in perms:
                    perms.append(perm)
                    changed = True
            if changed:
                bind.execute(
                    sa.text("UPDATE roles SET permissions = :perms WHERE id = :id"),
                    {"perms": json.dumps(perms), "id": role_id},
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("wiki_categories"):
        op.drop_table("wiki_categories")
