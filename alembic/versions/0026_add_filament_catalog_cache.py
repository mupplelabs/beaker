"""Add filament_catalog_cache table for Open Filament Database SQLite cache.

Revision ID: 0026_add_filament_catalog_cache
Revises: 0025_add_ams_event_queue_metadata
Create Date: 2026-12-23 00:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0026_add_filament_catalog_cache"
down_revision: Union[str, None] = "0025_add_ams_event_queue_metadata"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("filament_catalog_cache"):
        op.create_table(
            "filament_catalog_cache",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("ean", sa.String(length=32), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=False, server_default="openfilamentdb"),
            sa.Column("brand", sa.String(length=120), nullable=True),
            sa.Column("material", sa.String(length=32), nullable=True),
            sa.Column("color_name", sa.String(length=120), nullable=True),
            sa.Column("color_hex", sa.String(length=16), nullable=True),
            sa.Column("diameter_mm", sa.Float(), nullable=True),
            sa.Column("tare_weight_g", sa.Float(), nullable=True),
            sa.Column("net_weight_g", sa.Float(), nullable=True),
            sa.Column("temp_nozzle", sa.String(length=32), nullable=True),
            sa.Column("temp_bed", sa.String(length=32), nullable=True),
            sa.Column("dataset_version", sa.String(length=64), nullable=True),
            sa.Column("dataset_generated_at", sa.String(length=64), nullable=True),
            sa.Column("raw_json", sa.JSON(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("ean"),
        )
        op.create_index("ix_filament_catalog_cache_ean", "filament_catalog_cache", ["ean"], unique=True)
        op.create_index("ix_filament_catalog_cache_source", "filament_catalog_cache", ["source"])
        op.create_index("ix_filament_catalog_cache_brand", "filament_catalog_cache", ["brand"])
        op.create_index("ix_filament_catalog_cache_material", "filament_catalog_cache", ["material"])
        op.create_index(
            "ix_filament_catalog_cache_dataset_version",
            "filament_catalog_cache",
            ["dataset_version"],
        )
        op.create_index("ix_filament_catalog_cache_updated_at", "filament_catalog_cache", ["updated_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("filament_catalog_cache"):
        op.drop_table("filament_catalog_cache")
