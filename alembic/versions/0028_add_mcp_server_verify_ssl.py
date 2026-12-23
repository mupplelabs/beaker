"""Add verify_ssl column to mcp_servers for self-signed local HTTPS servers.

Revision ID: 0028_add_mcp_server_verify_ssl
Revises: 0027_add_mcp_servers
Create Date: 2026-12-23 16:08:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0028_add_mcp_server_verify_ssl"
down_revision: Union[str, None] = "0027_add_mcp_servers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("mcp_servers"):
        cols = {col["name"] for col in inspector.get_columns("mcp_servers")}
        if "verify_ssl" not in cols:
            op.add_column(
                "mcp_servers",
                sa.Column(
                    "verify_ssl",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.text("1"),
                ),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("mcp_servers"):
        cols = {col["name"] for col in inspector.get_columns("mcp_servers")}
        if "verify_ssl" in cols:
            op.drop_column("mcp_servers", "verify_ssl")
