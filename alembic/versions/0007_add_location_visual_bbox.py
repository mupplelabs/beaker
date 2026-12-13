"""Add visual_bbox JSON column to storage_locations for collection sub-compartments (Issues #13 & #24).

Revision ID: 0007_add_location_visual_bbox
Revises: 0006_phase2_collections_and_preview_mode
Create Date: 2026-12-13 16:40:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0007_add_location_visual_bbox"
down_revision: Union[str, None] = "0006_phase2_collections_and_preview_mode"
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


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("storage_locations"):
        loc_cols = {col["name"] for col in inspector.get_columns("storage_locations")}
        if "visual_bbox" in loc_cols:
            op.drop_column("storage_locations", "visual_bbox")
