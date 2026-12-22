"""Add ams_event_queue table for Bambu Lab AMS spool events.

Revision ID: 0023_add_ams_event_queue
Revises: 0022_add_item_soft_delete_and_audit_logs
Create Date: 2026-12-22 08:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023_add_ams_event_queue"
down_revision: Union[str, None] = "0022_add_item_soft_delete_and_audit_logs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("ams_event_queue"):
        op.create_table(
            "ams_event_queue",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("printer_id", sa.String(length=120), nullable=False),
            sa.Column("slot_index", sa.Integer(), nullable=False),
            sa.Column("last_printer_id", sa.String(length=120), nullable=True),
            sa.Column("last_slot_index", sa.Integer(), nullable=True),
            sa.Column("rfid_uid", sa.String(length=120), nullable=True),
            sa.Column("material", sa.String(length=80), nullable=True),
            sa.Column("color_hex", sa.String(length=32), nullable=True),
            sa.Column("vendor", sa.String(length=120), nullable=True),
            sa.Column("event_type", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("matched_item_id", sa.Integer(), nullable=True),
            sa.Column("seen_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("accumulated_consumed_g", sa.Float(), nullable=False, server_default="0.0"),
            sa.ForeignKeyConstraint(["matched_item_id"], ["items.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_ams_event_queue_printer_id", "ams_event_queue", ["printer_id"])
        op.create_index("ix_ams_event_queue_slot_index", "ams_event_queue", ["slot_index"])
        op.create_index("ix_ams_event_queue_rfid_uid", "ams_event_queue", ["rfid_uid"])
        op.create_index("ix_ams_event_queue_event_type", "ams_event_queue", ["event_type"])
        op.create_index("ix_ams_event_queue_status", "ams_event_queue", ["status"])
        op.create_index("ix_ams_event_queue_matched_item_id", "ams_event_queue", ["matched_item_id"])
        op.create_index("ix_ams_event_queue_last_seen_at", "ams_event_queue", ["last_seen_at"])
        op.create_index("ix_ams_event_queue_created_at", "ams_event_queue", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("ams_event_queue"):
        op.drop_table("ams_event_queue")
