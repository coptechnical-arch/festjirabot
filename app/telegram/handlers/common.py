"""/help, /cancel and the fallback for unknown commands.

Included last so it never shadows a real command handler.
"""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.i18n import t
from app.logging_setup import get_logger

log = get_logger(__name__)


def build() -> Router:
    router = Router(name="common")

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(t("help"))

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(t("cancelled"))

    @router.callback_query(F.data)
    async def stale_button(callback: CallbackQuery) -> None:
        """Nothing matched this button.

        Almost always a keyboard from a dialog that has already finished (or
        from a previous version of the bot): answering is what makes the
        difference between "broken" and "expired".
        """
        log.info("stale_callback", data=(callback.data or "")[:32])
        await callback.answer(t("button_expired"), show_alert=True)

    @router.message(F.text.startswith("/"))
    async def unknown_command(message: Message) -> None:
        """An unrecognised command deserves a hint rather than silence.

        In a group the reply is limited to commands explicitly addressed to
        this bot (`/foo@mybot`), otherwise the bot would answer other bots'
        commands when Telegram privacy mode is off.
        """
        text = message.text or ""
        if message.chat.type != "private" and "@" not in text.split(maxsplit=1)[0]:
            return
        await message.answer(t("unknown_command"))

    return router
