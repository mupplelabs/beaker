"""Add nullable nickname column to bambu_printers.

Revision ID: 0030_add_bambu_printer_nickname
Revises: 0029_add_bambu_printers
Create Date: 2026-12-23 22:35:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0030_add_bambu_printer_nickname"
down_revision: Union[str, None] = "0029_add_bambu_printers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("bambu_printers"):
        cols = {col["name"] for col in inspector.get_columns("bambu_printers")}
        if "nickname" not in cols:
            op.add_column(
                "bambu_printers",
                sa.Column("nickname", sa.String(length=120), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("bambu_printers"):
        cols = {col["name"] for col in inspector.get_columns("bambu_printers")}
        if "nickname" in cols:
            op.drop_column("bambu_printers", "nickname")
