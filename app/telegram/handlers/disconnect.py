"""/disconnect — unlink the chat and delete its stored credentials.

Atlassian exposes no token revocation API for apps, so the honest thing is to
delete everything on our side and point the user at their Atlassian profile,
where the grant can be removed manually.
"""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.i18n import t
from app.jira.oauth import MANAGE_APPS_URL
from app.logging_setup import get_logger
from app.telegram.handlers.deps import chat_payload, thread_id
from app.telegram.keyboards import DisconnectCallback, disconnect_confirm_keyboard

log = get_logger(__name__)


def build() -> Router:
    router = Router(name="disconnect")

    @router.message(Command("disconnect"))
    async def cmd_disconnect(
        message: Message,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        if message.from_user is None:
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            connected = chat.jira_account_id is not None

        if not connected:
            await message.answer(t("disconnect_nothing"))
            return

        await message.answer(
            t("disconnect_confirm"),
            reply_markup=disconnect_confirm_keyboard(message.from_user.id),
        )

    @router.callback_query(DisconnectCallback.filter())
    async def on_disconnect_callback(
        callback: CallbackQuery,
        callback_data: DisconnectCallback,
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

        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id, thread_id(message))
            if chat is None or chat.jira_account_id is None:
                await message.edit_text(t("disconnect_nothing"))
                await callback.answer()
                return

            account_id = chat.jira_account_id
            await chats_repo.purge_chat_data(session, chat)
            await chats_repo.unbind_account(session, chat)
            remaining = await chats_repo.count_chats_using_account(session, account_id)
            if remaining == 0:
                await accounts_repo.delete_account(session, account_id)

        log.info("chat_disconnected", chat_id=message.chat.id)
        await message.edit_text(t("disconnect_done", manage_url=MANAGE_APPS_URL))
        await callback.answer()

    return router
