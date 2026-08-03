"""/filters — saved Jira filters of the connected account."""

from __future__ import annotations

import httpx
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.i18n import t
from app.jira.client import JiraClient, JiraError
from app.jira.tokens import AccountRevokedError
from app.logging_setup import get_logger
from app.telegram.handlers.issues import PAGE_SIZE, run_query
from app.telegram.handlers.jira_deps import resolve_context
from app.telegram.keyboards import (
    FilterPageCallback,
    FilterRunCallback,
    filters_keyboard,
)

log = get_logger(__name__)


def build() -> Router:
    router = Router(name="filters")

    @router.message(Command("filters"))
    async def cmd_filters(
        message: Message,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        context = await resolve_context(message, settings, session_factory, http)
        if context is None:
            return
        await _show_filters(message, context.client, start_at=0, edit=False)

    @router.callback_query(FilterPageCallback.filter())
    async def on_filters_page(
        callback: CallbackQuery,
        callback_data: FilterPageCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return
        context = await resolve_context(message, settings, session_factory, http, announce=False)
        if context is None:
            await callback.answer(t("not_connected"), show_alert=True)
            return
        await callback.answer()
        await _show_filters(message, context.client, start_at=callback_data.start_at, edit=True)

    @router.callback_query(FilterRunCallback.filter())
    async def on_filter_run(
        callback: CallbackQuery,
        callback_data: FilterRunCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        redis: Redis,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return
        context = await resolve_context(message, settings, session_factory, http, announce=False)
        if context is None:
            await callback.answer(t("not_connected"), show_alert=True)
            return

        try:
            saved = await context.client.get_filter(callback_data.filter_id)
        except AccountRevokedError:
            await callback.answer()
            await message.answer(t("account_revoked"))
            return
        except JiraError as exc:
            log.warning("filter_fetch_failed", error=str(exc))
            await callback.answer(t("error_generic"), show_alert=True)
            return

        if not saved.jql:
            await callback.answer(t("filter_without_jql"), show_alert=True)
            return

        await callback.answer()
        await run_query(message, context, settings, redis, jql=saved.jql, title=saved.name)

    return router


async def _show_filters(message: Message, client: JiraClient, *, start_at: int, edit: bool) -> None:
    try:
        page = await client.search_filters(start_at=start_at, max_results=PAGE_SIZE)
    except AccountRevokedError:
        await message.answer(t("account_revoked"))
        return
    except JiraError as exc:
        log.warning("filters_fetch_failed", error=str(exc))
        await message.answer(t("error_generic"))
        return

    if not page.values:
        await message.answer(t("filters_empty"))
        return

    lines = [f"<b>{t('filters_title')}</b>", ""]
    for saved in page.values:
        star = "⭐ " if saved.favourite else ""
        lines.append(f"{star}{saved.name}")
    text = "\n".join(lines)
    markup = filters_keyboard(page, page_size=PAGE_SIZE)

    if edit:
        await message.edit_text(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)
