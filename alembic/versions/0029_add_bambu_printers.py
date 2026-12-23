"""Add bambu_printers table for multi-printer Bambu Lab AMS polling.

Revision ID: 0029_add_bambu_printers
Revises: 0028_add_mcp_server_verify_ssl
Create Date: 2026-12-23 22:10:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0029_add_bambu_printers"
down_revision: Union[str, None] = "0028_add_mcp_server_verify_ssl"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("bambu_printers"):
        op.create_table(
            "bambu_printers",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("printer_id", sa.String(length=80), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("host", sa.String(length=180), nullable=False),
            sa.Column("port", sa.Integer(), nullable=False, server_default=sa.text("8883")),
            sa.Column("tls", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("serial_number", sa.String(length=80), nullable=False),
            sa.Column("access_code", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("last_synced_at", sa.DateTime(), nullable=True),
            sa.Column("last_status", sa.String(length=32), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_bambu_printers_printer_id", "bambu_printers", ["printer_id"], unique=True)
        op.create_index("ix_bambu_printers_serial_number", "bambu_printers", ["serial_number"], unique=False)
        op.create_index("ix_bambu_printers_enabled", "bambu_printers", ["enabled"], unique=False)
        op.create_index("ix_bambu_printers_updated_at", "bambu_printers", ["updated_at"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("bambu_printers"):
        op.drop_index("ix_bambu_printers_updated_at", table_name="bambu_printers")
        op.drop_index("ix_bambu_printers_enabled", table_name="bambu_printers")
        op.drop_index("ix_bambu_printers_serial_number", table_name="bambu_printers")
        op.drop_index("ix_bambu_printers_printer_id", table_name="bambu_printers")
        op.drop_table("bambu_printers")
