"""Add Item soft-delete columns and audit_logs table.

Revision ID: 0022_add_item_soft_delete_and_audit_logs
Revises: 0021_add_location_custom_type_label
Create Date: 2026-12-22 01:40:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022_add_item_soft_delete_and_audit_logs"
down_revision: Union[str, None] = "0021_add_location_custom_type_label"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("items"):
        item_cols = {col["name"] for col in inspector.get_columns("items")}
        item_indexes = {idx["name"] for idx in inspector.get_indexes("items")}
        with op.batch_alter_table("items") as batch_op:
            if "deleted_at" not in item_cols:
                batch_op.add_column(sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
            if "deleted_by_user_id" not in item_cols:
                batch_op.add_column(sa.Column("deleted_by_user_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_items_deleted_by_user_id", "users", ["deleted_by_user_id"], ["id"]
                )
        if "ix_items_deleted_at" not in item_indexes:
            op.create_index("ix_items_deleted_at", "items", ["deleted_at"])

    if not inspector.has_table("audit_logs"):
        op.create_table(
            "audit_logs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("entity_type", sa.String(length=64), nullable=False),
            sa.Column("entity_id", sa.Integer(), nullable=False),
            sa.Column("entity_label", sa.String(length=255), nullable=False),
            sa.Column("plugin_type", sa.String(length=64), nullable=True),
            sa.Column("action", sa.String(length=32), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=True),
            sa.Column("snapshot_json", sa.JSON(), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_audit_logs_entity_type", "audit_logs", ["entity_type"])
        op.create_index("ix_audit_logs_entity_id", "audit_logs", ["entity_id"])
        op.create_index("ix_audit_logs_plugin_type", "audit_logs", ["plugin_type"])
        op.create_index("ix_audit_logs_action", "audit_logs", ["action"])
        op.create_index("ix_audit_logs_user_id", "audit_logs", ["user_id"])
        op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("audit_logs"):
        op.drop_table("audit_logs")

    if inspector.has_table("items"):
        item_cols = {col["name"] for col in inspector.get_columns("items")}
        item_indexes = {idx["name"] for idx in inspector.get_indexes("items")}
        if "ix_items_deleted_at" in item_indexes:
            op.drop_index("ix_items_deleted_at", table_name="items")
        with op.batch_alter_table("items") as batch_op:
            if "deleted_by_user_id" in item_cols:
                batch_op.drop_constraint("fk_items_deleted_by_user_id", type_="foreignkey")
                batch_op.drop_column("deleted_by_user_id")
            if "deleted_at" in item_cols:
                batch_op.drop_column("deleted_at")
