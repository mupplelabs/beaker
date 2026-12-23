"""Add mcp_servers table for remote HTTP/SSE MCP client configuration.

Revision ID: 0027_add_mcp_servers
Revises: 0026_add_filament_catalog_cache
Create Date: 2026-12-23 15:50:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0027_add_mcp_servers"
down_revision: Union[str, None] = "0026_add_filament_catalog_cache"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("mcp_servers"):
        op.create_table(
            "mcp_servers",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("slug", sa.String(length=80), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column(
                "transport",
                sa.String(length=32),
                nullable=False,
                server_default="streamable_http",
            ),
            sa.Column("url", sa.String(length=500), nullable=False),
            sa.Column("headers_json", sa.JSON(), nullable=False),
            sa.Column(
                "require_confirmation",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
            ),
            sa.Column(
                "min_permission",
                sa.String(length=64),
                nullable=False,
                server_default="item:read",
            ),
            sa.Column("cached_tools_json", sa.JSON(), nullable=False),
            sa.Column(
                "last_status",
                sa.String(length=32),
                nullable=False,
                server_default="disabled",
            ),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("slug"),
        )
        op.create_index("ix_mcp_servers_slug", "mcp_servers", ["slug"], unique=True)
        op.create_index("ix_mcp_servers_enabled", "mcp_servers", ["enabled"])
        op.create_index("ix_mcp_servers_updated_at", "mcp_servers", ["updated_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("mcp_servers"):
        op.drop_table("mcp_servers")
