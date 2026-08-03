"""/start — greeting plus a shortcut into the OAuth flow."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.i18n import t
from app.telegram.handlers.deps import chat_payload


def build() -> Router:
    """A fresh Router per dispatcher — routers cannot be reattached."""
    router = Router(name="start")

    @router.message(CommandStart())
    async def cmd_start(
        message: Message,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_scope(session_factory) as session:
            await chats_repo.upsert(session, **chat_payload(message))
        await message.answer(t("start"))

    return router
