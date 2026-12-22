"""Add material_label and color_name columns to ams_event_queue.

Revision ID: 0024_add_ams_event_queue_labels
Revises: 0023_add_ams_event_queue
Create Date: 2026-12-22 12:40:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0024_add_ams_event_queue_labels"
down_revision: Union[str, None] = "0023_add_ams_event_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("ams_event_queue"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("ams_event_queue")}
    if "material_label" not in existing_cols:
        op.add_column(
            "ams_event_queue",
            sa.Column("material_label", sa.String(length=160), nullable=True),
        )
    if "color_name" not in existing_cols:
        op.add_column(
            "ams_event_queue",
            sa.Column("color_name", sa.String(length=120), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("ams_event_queue"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("ams_event_queue")}
    if "color_name" in existing_cols:
        op.drop_column("ams_event_queue", "color_name")
    if "material_label" in existing_cols:
        op.drop_column("ams_event_queue", "material_label")
