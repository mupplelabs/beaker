"""Add assistant_threads table and thread_id column on assistant_messages.

Revision ID: 0036_add_assistant_threads
Revises: 0035_add_project_task_overdue_notified_at
Create Date: 2026-12-28 14:15:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0036_add_assistant_threads"
down_revision: Union[str, None] = "0035_add_project_task_overdue_notified_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("assistant_threads"):
        op.create_table(
            "assistant_threads",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("title", sa.String(length=120), nullable=False, server_default="Neuer Chat"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_assistant_threads_user_id", "assistant_threads", ["user_id"])
        op.create_index("ix_assistant_threads_created_at", "assistant_threads", ["created_at"])
        op.create_index("ix_assistant_threads_updated_at", "assistant_threads", ["updated_at"])

    if inspector.has_table("assistant_messages"):
        cols = {col["name"] for col in inspector.get_columns("assistant_messages")}
        if "thread_id" not in cols:
            with op.batch_alter_table("assistant_messages") as batch_op:
                batch_op.add_column(sa.Column("thread_id", sa.Integer(), nullable=True))
                batch_op.create_index("ix_assistant_messages_thread_id", ["thread_id"])
                batch_op.create_foreign_key(
                    "fk_assistant_messages_thread_id",
                    "assistant_threads",
                    ["thread_id"],
                    ["id"],
                    ondelete="CASCADE",
                )

            # Migrate existing orphan messages into one default thread per user_id
            user_rows = bind.execute(
                sa.text("SELECT DISTINCT user_id FROM assistant_messages WHERE thread_id IS NULL")
            ).fetchall()
            now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
            for (uid,) in user_rows:
                res = bind.execute(
                    sa.text(
                        "INSERT INTO assistant_threads (user_id, title, created_at, updated_at) "
                        "VALUES (:uid, :title, :created_at, :updated_at)"
                    ),
                    {
                        "uid": uid,
                        "title": "Chat",
                        "created_at": now_dt,
                        "updated_at": now_dt,
                    },
                )
                thread_id = res.lastrowid
                if uid is None:
                    bind.execute(
                        sa.text(
                            "UPDATE assistant_messages SET thread_id = :tid "
                            "WHERE user_id IS NULL AND thread_id IS NULL"
                        ),
                        {"tid": thread_id},
                    )
                else:
                    bind.execute(
                        sa.text(
                            "UPDATE assistant_messages SET thread_id = :tid "
                            "WHERE user_id = :uid AND thread_id IS NULL"
                        ),
                        {"tid": thread_id, "uid": uid},
                    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("assistant_messages"):
        cols = {col["name"] for col in inspector.get_columns("assistant_messages")}
        if "thread_id" in cols:
            with op.batch_alter_table("assistant_messages") as batch_op:
                batch_op.drop_constraint("fk_assistant_messages_thread_id", type_="foreignkey")
                batch_op.drop_index("ix_assistant_messages_thread_id")
                batch_op.drop_column("thread_id")
    if inspector.has_table("assistant_threads"):
        op.drop_table("assistant_threads")
