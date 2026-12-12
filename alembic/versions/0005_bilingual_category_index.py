"""Bilingual Category Index (`slug`, `name_en`, `name_de`, `aliases`, `is_system`) and automatic DE/EN duplicate cleanup.

Revision ID: 0005_bilingual_category_index
Revises: 0004_add_unassigned_quantity
Create Date: 2026-12-12 17:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.services.category_resolver_service import CategoryResolverService

revision: str = "0005_bilingual_category_index"
down_revision: Union[str, None] = "0004_add_unassigned_quantity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    CategoryResolverService.migrate_and_deduplicate_categories_sync(bind)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("categories"):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("categories")}
    if "name" not in existing_cols:
        op.add_column(
            "categories",
            sa.Column("name", sa.String(length=120), nullable=False, server_default=""),
        )
        bind.execute(
            sa.text(
                "UPDATE categories SET name = CASE "
                "WHEN TRIM(COALESCE(name_en, '')) != '' THEN name_en "
                "ELSE COALESCE(name_de, slug, 'Category') END"
            )
        )
        op.create_index("ix_categories_name", "categories", ["name"], unique=False)
