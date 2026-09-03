"""/connect — start the OAuth 2.0 (3LO) flow for this chat.

In a group the bot inherits the permissions of whoever connects, so every
member sees whatever that account can see. That is spelled out and has to be
acknowledged before any authorize link is issued.
"""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import oauth_states as states_repo
from app.i18n import t
from app.jira.oauth import build_authorize_url, generate_state
from app.logging_setup import get_logger
from app.telegram.handlers.deps import account_label, chat_payload, thread_id
from app.telegram.keyboards import ConnectCallback, authorize_keyboard, connect_confirm_keyboard

log = get_logger(__name__)


def build() -> Router:
    router = Router(name="connect")

    @router.message(Command("connect"))
    async def cmd_connect(
        message: Message,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        if message.from_user is None:
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            already_connected = chat.is_connected
            label = account_label(chat)
            is_group = chat.is_group

        if already_connected:
            await message.answer(t("connect_already", display_name=label))
            return

        if is_group:
            warning = t("connect_group_warning")
            if thread_id(message):
                warning += t("connect_topic_note")
            await message.answer(
                warning,
                reply_markup=connect_confirm_keyboard(message.from_user.id),
            )
            return

        await _send_authorize_link(message, settings, session_factory, message.from_user.id)

    @router.callback_query(ConnectCallback.filter())
    async def on_connect_callback(
        callback: CallbackQuery,
        callback_data: ConnectCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        if callback.from_user.id != callback_data.user_id:
            await callback.answer(t("callback_not_yours"), show_alert=True)
            return

        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        if callback_data.action == "cancel":
            await message.edit_text(t("cancelled"))
            await callback.answer()
            return

        await message.edit_reply_markup(reply_markup=None)
        await _send_authorize_link(message, settings, session_factory, callback.from_user.id)
        await callback.answer()

    return router


async def _send_authorize_link(
    message: Message,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    telegram_user_id: int,
) -> None:
    """Persist a single-use state and hand the user the consent URL."""
    state = generate_state()
    topic = thread_id(message)
    async with session_scope(session_factory) as session:
        await states_repo.create(
            session,
            state=state,
            telegram_chat_id=message.chat.id,
            # The connection belongs to the topic it was started from, and so
            # does the confirmation that comes back through the worker.
            telegram_message_thread_id=topic,
            telegram_user_id=telegram_user_id,
            ttl_sec=settings.oauth_state_ttl_sec,
        )

    log.info("oauth_started", chat_id=message.chat.id, message_thread_id=topic)
    await message.answer(
        t("connect_intro", ttl_min=settings.oauth_state_ttl_sec // 60),
        reply_markup=authorize_keyboard(build_authorize_url(settings, state)),
    )
