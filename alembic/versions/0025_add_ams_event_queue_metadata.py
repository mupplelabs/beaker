"""Add metadata_json column to ams_event_queue.

Revision ID: 0025_add_ams_event_queue_metadata
Revises: 0024_add_ams_event_queue_labels
Create Date: 2026-12-22 12:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0025_add_ams_event_queue_metadata"
down_revision: Union[str, None] = "0024_add_ams_event_queue_labels"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("ams_event_queue"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("ams_event_queue")}
    if "metadata_json" not in existing_cols:
        op.add_column(
            "ams_event_queue",
            sa.Column("metadata_json", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("ams_event_queue"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("ams_event_queue")}
    if "metadata_json" in existing_cols:
        op.drop_column("ams_event_queue", "metadata_json")
