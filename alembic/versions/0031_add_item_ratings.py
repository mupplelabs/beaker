"""Add item_ratings table for multi-user community ratings (#63).

Revision ID: 0031_add_item_ratings
Revises: 0030_add_bambu_printer_nickname
Create Date: 2026-12-26 01:16:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0031_add_item_ratings"
down_revision: Union[str, None] = "0030_add_bambu_printer_nickname"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("item_ratings"):
        op.create_table(
            "item_ratings",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("item_id", sa.Integer(), sa.ForeignKey("items.id"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("score", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("item_id", "user_id", name="uq_item_ratings_item_user"),
        )
        op.create_index("ix_item_ratings_item_id", "item_ratings", ["item_id"])
        op.create_index("ix_item_ratings_user_id", "item_ratings", ["user_id"])
        op.create_index("ix_item_ratings_updated_at", "item_ratings", ["updated_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("item_ratings"):
        op.drop_table("item_ratings")
