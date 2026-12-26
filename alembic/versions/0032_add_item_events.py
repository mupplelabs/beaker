"""Add item_events table for generic lifecycle/event log (#67).

Revision ID: 0032_add_item_events
Revises: 0031_add_item_ratings
Create Date: 2026-12-26 02:25:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0032_add_item_events"
down_revision: Union[str, None] = "0031_add_item_ratings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("item_events"):
        op.create_table(
            "item_events",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("item_id", sa.Integer(), sa.ForeignKey("items.id"), nullable=False),
            sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("event_type", sa.String(length=32), nullable=False),
            sa.Column("summary", sa.String(length=255), nullable=False),
            sa.Column("details", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_item_events_item_id", "item_events", ["item_id"])
        op.create_index("ix_item_events_actor_user_id", "item_events", ["actor_user_id"])
        op.create_index("ix_item_events_event_type", "item_events", ["event_type"])
        op.create_index("ix_item_events_created_at", "item_events", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("item_events"):
        op.drop_table("item_events")
