"""Small helpers shared by handlers."""

from __future__ import annotations

from typing import Any

from aiogram.types import Message

from app.db.models import Chat


def chat_payload(message: Message) -> dict[str, Any]:
    """Arguments for chats_repo.upsert derived from an incoming message."""
    chat = message.chat
    title = chat.title or chat.full_name or None
    return {
        "telegram_chat_id": chat.id,
        "chat_type": chat.type,
        "title": title,
    }


def account_label(chat: Chat) -> str:
    """Human-readable owner of the chat's Jira connection."""
    account = chat.jira_account
    if account is None:
        return "—"
    return account.display_name or account.atlassian_account_id
