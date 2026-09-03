"""Small helpers shared by handlers."""

from __future__ import annotations

from typing import Any

from aiogram.types import Message

from app.db.models import Chat


def thread_id(message: Message) -> int:
    """Which forum topic this message belongs to; 0 when it belongs to none.

    Telegram fills `message_thread_id` for replies in ordinary supergroups too,
    so `is_topic_message` is the only trustworthy signal — the same rule
    aiogram itself applies when answering.
    """
    if message.is_topic_message and message.message_thread_id is not None:
        return message.message_thread_id
    return 0


def chat_payload(message: Message) -> dict[str, Any]:
    """Arguments for chats_repo.upsert derived from an incoming message."""
    chat = message.chat
    title = chat.title or chat.full_name or None
    return {
        "telegram_chat_id": chat.id,
        "message_thread_id": thread_id(message),
        "chat_type": chat.type,
        "title": title,
    }


def account_label(chat: Chat) -> str:
    """Human-readable owner of the chat's Jira connection."""
    account = chat.jira_account
    if account is None:
        return "—"
    return account.display_name or account.atlassian_account_id
