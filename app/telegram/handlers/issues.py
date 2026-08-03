"""/issues — one-off JQL queries and ready-made presets."""

from __future__ import annotations

import httpx
from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.i18n import t
from app.jira.client import JiraClient, JiraError, JiraPermissionError
from app.jira.tokens import AccountRevokedError
from app.logging_setup import get_logger
from app.telegram.handlers.jira_deps import ChatContext, resolve_context
from app.telegram.keyboards import (
    IssuesPageCallback,
    PresetCallback,
    more_keyboard,
    preset_keyboard,
)
from app.telegram.paging import PageState, load_page, save_page, update_page
from app.telegram.renderers import issue_list

log = get_logger(__name__)

PAGE_SIZE = 10

# JQL is built from `currentUser()`, so every preset is evaluated with the
# permissions of the account connected to this chat.
PRESETS: dict[str, tuple[str, str]] = {
    "my_open": (
        "Мої відкриті",
        "assignee = currentUser() AND resolution IS EMPTY ORDER BY updated DESC",
    ),
    "reported": (
        "Створені мною",
        "reporter = currentUser() AND resolution IS EMPTY ORDER BY created DESC",
    ),
    "watching": (
        "Я стежу",
        "watcher = currentUser() AND resolution IS EMPTY ORDER BY updated DESC",
    ),
    "today": (
        "Оновлені сьогодні",
        "updated >= startOfDay() ORDER BY updated DESC",
    ),
}


def build() -> Router:
    router = Router(name="issues")

    @router.message(Command("issues"))
    async def cmd_issues(
        message: Message,
        command: CommandObject,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        redis: Redis,
    ) -> None:
        context = await resolve_context(message, settings, session_factory, http)
        if context is None:
            return

        jql = (command.args or "").strip()
        if not jql:
            await message.answer(t("issues_pick_preset"), reply_markup=preset_keyboard(PRESETS))
            return

        errors = await _validate(context.client, jql)
        if errors:
            await message.answer(t("jql_invalid", errors="\n".join(f"• {e}" for e in errors)))
            return

        await run_query(message, context, settings, redis, jql=jql, title=t("issues_title"))

    @router.callback_query(PresetCallback.filter())
    async def on_preset(
        callback: CallbackQuery,
        callback_data: PresetCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        redis: Redis,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        preset = PRESETS.get(callback_data.name)
        if preset is None:
            await callback.answer(t("error_generic"), show_alert=True)
            return

        context = await resolve_context(message, settings, session_factory, http)
        if context is None:
            await callback.answer()
            return

        title, jql = preset
        await callback.answer()
        await run_query(message, context, settings, redis, jql=jql, title=title)

    @router.callback_query(IssuesPageCallback.filter())
    async def on_next_page(
        callback: CallbackQuery,
        callback_data: IssuesPageCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        redis: Redis,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        state = await load_page(redis, callback_data.key)
        if state is None:
            await callback.answer(t("page_expired"), show_alert=True)
            return

        context = await resolve_context(message, settings, session_factory, http, announce=False)
        if context is None:
            await callback.answer(t("not_connected"), show_alert=True)
            return

        await callback.answer()
        await run_query(
            message,
            context,
            settings,
            redis,
            jql=state.jql,
            title=state.title,
            page_token=state.next_page_token,
            page=state.page + 1,
            page_key=callback_data.key,
        )

    return router


async def _validate(client: JiraClient, jql: str) -> list[str]:
    try:
        return await client.validate_jql(jql)
    except JiraError as exc:
        return [str(exc)]


async def run_query(
    message: Message,
    context: ChatContext,
    settings: Settings,
    redis: Redis,
    *,
    jql: str,
    title: str,
    page_token: str | None = None,
    page: int = 1,
    page_key: str | None = None,
) -> None:
    """Fetch one page and render it, offering a button for the next one."""
    try:
        result = await context.client.search_issues(
            jql, max_results=PAGE_SIZE, next_page_token=page_token
        )
    except AccountRevokedError:
        await message.answer(t("account_revoked"))
        return
    except JiraPermissionError:
        await message.answer(t("jira_forbidden"))
        return
    except JiraError as exc:
        log.warning("issues_query_failed", chat_id=message.chat.id, error=str(exc))
        await message.answer(t("jql_failed", reason=str(exc)))
        return

    subtitle = t("issues_page", page=page) if page > 1 else None
    text = issue_list(result.issues, settings.jira_site_url, title=title, subtitle=subtitle)

    markup = None
    if result.has_more and result.next_page_token:
        state = PageState(jql=jql, title=title, next_page_token=result.next_page_token, page=page)
        if page_key is None:
            page_key = await save_page(redis, state)
        else:
            await update_page(redis, page_key, state)
        markup = more_keyboard(page_key)

    await message.answer(text, reply_markup=markup)
