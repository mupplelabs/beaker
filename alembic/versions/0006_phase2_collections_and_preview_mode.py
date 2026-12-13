"""Add LocationType, collection_annotations, ItemPreviewMode, and crop_image_path (Phase 2 Issues #13 & #24).

Revision ID: 0006_phase2_collections_and_preview_mode
Revises: 0005_bilingual_category_index
Create Date: 2026-12-13 11:25:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0006_phase2_collections_and_preview_mode"
down_revision: Union[str, None] = "0005_bilingual_category_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "location_type" not in loc_cols:
            op.add_column(
                "storage_locations",
                sa.Column(
                    "location_type",
                    sa.String(length=24),
                    nullable=False,
                    server_default="STANDARD",
                ),
            )
            op.create_index(
                "ix_storage_locations_location_type",
                "storage_locations",
                ["location_type"],
                unique=False,
            )
        if "collection_annotations" not in loc_cols:
            op.add_column(
                "storage_locations",
                sa.Column(
                    "collection_annotations",
                    sa.JSON(),
                    nullable=False,
                    server_default="[]",
                ),
            )

    if inspector.has_table("items"):
        item_cols = {col["name"] for col in inspector.get_columns("items")}
        if "crop_image_path" not in item_cols:
            op.add_column(
                "items",
                sa.Column("crop_image_path", sa.String(length=512), nullable=True),
            )
        if "preview_mode" not in item_cols:
            op.add_column(
                "items",
                sa.Column(
                    "preview_mode",
                    sa.String(length=24),
                    nullable=False,
                    server_default="FOOTPRINT",
                ),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("items"):
        item_cols = {col["name"] for col in inspector.get_columns("items")}
        if "preview_mode" in item_cols:
            op.drop_column("items", "preview_mode")
        if "crop_image_path" in item_cols:
            op.drop_column("items", "crop_image_path")
    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "collection_annotations" in loc_cols:
            op.drop_column("storage_locations", "collection_annotations")
        if "location_type" in loc_cols:
            op.drop_index("ix_storage_locations_location_type", table_name="storage_locations")
            op.drop_column("storage_locations", "location_type")
