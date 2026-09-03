"""forum topics: one chat row per (chat, topic)

Revision ID: 7c41ab90e5d2
Revises: 952b890ee032
Create Date: 2026-09-03 15:10:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c41ab90e5d2"
down_revision: str | None = "952b890ee032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing rows describe the chat as a whole, which is topic 0.
    op.add_column(
        "chats",
        sa.Column("message_thread_id", sa.BigInteger(), server_default="0", nullable=False),
    )
    # The identity is now (chat, topic): the same supergroup may hold several
    # independent connections, one per forum topic.
    op.drop_constraint("chats_telegram_chat_id_key", "chats", type_="unique")
    op.create_unique_constraint(
        "uq_chats_chat_thread", "chats", ["telegram_chat_id", "message_thread_id"]
    )
    op.create_index("ix_chats_telegram_chat_id", "chats", ["telegram_chat_id"], unique=False)

    op.add_column(
        "oauth_states",
        sa.Column(
            "telegram_message_thread_id", sa.BigInteger(), server_default="0", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("oauth_states", "telegram_message_thread_id")

    # Only the topic-less rows can survive a unique key on the chat id alone.
    op.execute("DELETE FROM chats WHERE message_thread_id <> 0")
    op.drop_index("ix_chats_telegram_chat_id", table_name="chats")
    op.drop_constraint("uq_chats_chat_thread", "chats", type_="unique")
    op.create_unique_constraint("chats_telegram_chat_id_key", "chats", ["telegram_chat_id"])
    op.drop_column("chats", "message_thread_id")
