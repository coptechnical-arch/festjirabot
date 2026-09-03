"""A Telegram bot session that records API calls instead of making them.

Lets tests feed real Update objects through the real dispatcher and then
inspect exactly what the bot tried to send.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.methods import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from aiogram.types import Chat as TgChat

BOT_ID = 123456
BOT_USER = User(id=BOT_ID, is_bot=True, first_name="JiraBot", username="jira_test_bot")


class RecordingSession(BaseSession):
    """Captures outgoing methods; returns plausible API results."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self._message_id = 1000

    @property
    def texts(self) -> list[str]:
        return [getattr(call, "text", "") for call in self.calls if hasattr(call, "text")]

    def markups(self) -> list[InlineKeyboardMarkup | None]:
        return [getattr(call, "reply_markup", None) for call in self.calls]

    def method_names(self) -> list[str]:
        return [type(call).__name__ for call in self.calls]

    async def close(self) -> None:
        return None

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        self.calls.append(method)
        self._message_id += 1
        chat_id = getattr(method, "chat_id", 1)
        if type(method).__name__ in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup"}:
            return Message(
                message_id=self._message_id,
                date=datetime.now(UTC),
                chat=TgChat(id=int(chat_id), type="private"),
                from_user=BOT_USER,
                text=getattr(method, "text", None),
            )
        return True

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        yield b""


def make_bot(session: RecordingSession) -> Bot:
    return Bot(
        token=f"{BOT_ID}:test-token",
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def message_update(
    text: str,
    *,
    chat_id: int = 100,
    chat_type: str = "private",
    user_id: int = 200,
    title: str | None = None,
    update_id: int = 1,
    message_thread_id: int | None = None,
) -> Update:
    """One incoming message. `message_thread_id` puts it inside a forum topic."""
    chat = TgChat(id=chat_id, type=chat_type, title=title)
    user = User(id=user_id, is_bot=False, first_name="Іван")
    message = Message(
        message_id=update_id,
        date=datetime.now(UTC),
        chat=chat,
        from_user=user,
        text=text,
        message_thread_id=message_thread_id,
        is_topic_message=message_thread_id is not None,
        entities=(
            [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
            if text.startswith("/")
            else None
        ),
    )
    return Update(update_id=update_id, message=message)


def callback_update(
    data: str,
    *,
    chat_id: int = 100,
    chat_type: str = "private",
    user_id: int = 200,
    update_id: int = 2,
    message_thread_id: int | None = None,
) -> Update:
    chat = TgChat(id=chat_id, type=chat_type)
    user = User(id=user_id, is_bot=False, first_name="Іван")
    message = Message(
        message_id=update_id,
        date=datetime.now(UTC),
        chat=chat,
        from_user=BOT_USER,
        text="…",
        message_thread_id=message_thread_id,
        is_topic_message=message_thread_id is not None,
    )
    query = CallbackQuery(
        id=f"cb-{update_id}",
        from_user=user,
        chat_instance="ci",
        message=message,
        data=data,
    )
    return Update(update_id=update_id, callback_query=query)
