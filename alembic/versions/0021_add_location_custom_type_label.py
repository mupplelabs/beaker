"""Add custom_type_label to storage_locations.

Revision ID: 0021_add_location_custom_type_label
Revises: 0020_add_wiki_page_is_stale
Create Date: 2026-12-21 20:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0021_add_location_custom_type_label"
down_revision: Union[str, None] = "0020_add_wiki_page_is_stale"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "custom_type_label" not in loc_cols:
            op.add_column(
                "storage_locations",
                sa.Column("custom_type_label", sa.String(length=64), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "custom_type_label" in loc_cols:
            op.drop_column("storage_locations", "custom_type_label")
