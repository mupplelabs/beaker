"""Add explicit hierarchy_type and ensure visual_bbox on storage_locations (Phase 2 Sprint 2E).

Revision ID: 0013_add_location_hierarchy_type
Revises: 0012_add_wiki_visibility_and_collaborators
Create Date: 2026-12-16 09:15:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0013_add_location_hierarchy_type"
down_revision: Union[str, None] = "0012_add_wiki_visibility_and_collaborators"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "visual_bbox" not in loc_cols:
            op.add_column(
                "storage_locations",
                sa.Column("visual_bbox", sa.JSON(), nullable=True),
            )
        if "hierarchy_type" not in loc_cols:
            op.add_column(
                "storage_locations",
                sa.Column(
                    "hierarchy_type",
                    sa.String(length=24),
                    nullable=False,
                    server_default="cabinet",
                ),
            )
            bind.execute(
                sa.text(
                    """
                    UPDATE storage_locations
                    SET hierarchy_type = CASE
                        WHEN UPPER(COALESCE(location_type, '')) = 'COLLECTION' THEN 'collection'
                        WHEN parent_id IS NULL AND EXISTS (
                            SELECT 1 FROM storage_locations AS c1
                            JOIN storage_locations AS c2 ON c2.parent_id = c1.id
                            WHERE c1.parent_id = storage_locations.id
                              AND UPPER(COALESCE(c1.location_type, '')) != 'COLLECTION'
                        ) THEN 'room'
                        WHEN parent_id IS NULL THEN 'cabinet'
                        WHEN EXISTS (
                            SELECT 1 FROM storage_locations AS c1
                            WHERE c1.parent_id = storage_locations.id
                        ) THEN 'shelf'
                        ELSE 'bin'
                    END
                    """
                )
            )
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("storage_locations")}
        if "ix_storage_locations_hierarchy_type" not in existing_indexes:
            op.create_index(
                "ix_storage_locations_hierarchy_type",
                "storage_locations",
                ["hierarchy_type"],
                unique=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("storage_locations"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("storage_locations")}
        if "ix_storage_locations_hierarchy_type" in existing_indexes:
            op.drop_index("ix_storage_locations_hierarchy_type", table_name="storage_locations")
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "hierarchy_type" in loc_cols:
            with op.batch_alter_table("storage_locations") as batch_op:
                batch_op.drop_column("hierarchy_type")
