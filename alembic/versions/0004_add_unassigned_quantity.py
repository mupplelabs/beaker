"""Add unassigned_quantity column to items for stock without an assigned storage location.

Revision ID: 0004_add_unassigned_quantity
Revises: 0003_add_ai_usage_logs
Create Date: 2026-12-11 23:55:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_add_unassigned_quantity"
down_revision: Union[str, None] = "0003_add_ai_usage_logs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("items"):
        existing_cols = {col["name"] for col in inspector.get_columns("items")}
        if "unassigned_quantity" not in existing_cols:
            op.add_column(
                "items",
                sa.Column("unassigned_quantity", sa.Float(), nullable=False, server_default="0.0"),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("items"):
        existing_cols = {col["name"] for col in inspector.get_columns("items")}
        if "unassigned_quantity" in existing_cols:
            op.drop_column("items", "unassigned_quantity")
