"""/watch, /unwatch, /watchlist — subscription management.

`/watch` accepts a shortcut argument (`/watch PROJ`, `/watch PROJ-123`,
`/watch project = X AND ...`) and otherwise walks through a small FSM:
target type -> value -> what to notify about.

The last step is a checkbox screen rather than a few canned presets: people
want "status and assignee, nothing else", and that is exactly what
`field_allowlist` can express.
"""

from __future__ import annotations

import re

import httpx
from aiogram import F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import subscriptions as subs_repo
from app.i18n import t
from app.jira.client import JiraError
from app.jira.tokens import AccountRevokedError
from app.logging_setup import get_logger
from app.queue import JobEnqueuer, enqueue_webhook_sync
from app.telegram import event_options
from app.telegram.handlers.deps import chat_payload, thread_id
from app.telegram.handlers.jira_deps import ChatContext, resolve_context
from app.telegram.keyboards import (
    EventBulkCallback,
    EventToggleCallback,
    TargetTypeCallback,
    UnwatchCallback,
    WatchFilterCallback,
    WatchFilterPageCallback,
    event_checkbox_keyboard,
    target_type_keyboard,
    unwatch_keyboard,
    watch_filters_keyboard,
)

log = get_logger(__name__)

ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+$")
FILTERS_PAGE_SIZE = 10


class WatchStates(StatesGroup):
    choosing_type = State()
    entering_value = State()
    choosing_filter = State()
    choosing_events = State()


def build() -> Router:
    router = Router(name="watch")

    @router.message(Command("watch"))
    async def cmd_watch(
        message: Message,
        command: CommandObject,
        state: FSMContext,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        context = await resolve_context(message, settings, session_factory, http)
        if context is None:
            return

        argument = (command.args or "").strip()
        if not argument:
            await state.set_state(WatchStates.choosing_type)
            await message.answer(t("watch_choose_type"), reply_markup=target_type_keyboard())
            return

        target_type, target_value = classify_target(argument)
        await _ask_events(message, state, target_type, target_value, target_value)

    @router.callback_query(TargetTypeCallback.filter(), StateFilter(WatchStates.choosing_type))
    async def on_target_type(
        callback: CallbackQuery,
        callback_data: TargetTypeCallback,
        state: FSMContext,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        await callback.answer()
        if callback_data.target_type == "filter":
            await state.set_state(WatchStates.choosing_filter)
            await _show_filters(message, settings, session_factory, http, start_at=0)
            return

        await state.update_data(target_type=callback_data.target_type)
        await state.set_state(WatchStates.entering_value)
        await message.answer(t(f"watch_prompt_{callback_data.target_type}"))

    @router.callback_query(WatchFilterPageCallback.filter())
    async def on_filters_page(
        callback: CallbackQuery,
        callback_data: WatchFilterPageCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return
        await callback.answer()
        await _show_filters(
            message, settings, session_factory, http, start_at=callback_data.start_at, edit=True
        )

    @router.callback_query(WatchFilterCallback.filter())
    async def on_filter_chosen(
        callback: CallbackQuery,
        callback_data: WatchFilterCallback,
        state: FSMContext,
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

        try:
            saved = await context.client.get_filter(callback_data.filter_id)
        except (JiraError, AccountRevokedError):
            await callback.answer(t("error_generic"), show_alert=True)
            return

        await callback.answer()
        # The filter id is stored rather than its JQL, so editing the filter
        # in Jira changes what this subscription matches.
        await _ask_events(message, state, "filter", callback_data.filter_id, saved.name)

    @router.message(StateFilter(WatchStates.entering_value), F.text)
    async def on_target_value(
        message: Message,
        state: FSMContext,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        data = await state.get_data()
        target_type = str(data.get("target_type") or "project")
        value = (message.text or "").strip()
        if not value:
            await message.answer(t("watch_value_empty"))
            return

        if target_type == "jql":
            context = await resolve_context(message, settings, session_factory, http)
            if context is None:
                await state.clear()
                return
            errors = await _validate_jql(context, value)
            if errors:
                await message.answer(t("jql_invalid", errors="\n".join(f"• {e}" for e in errors)))
                return
        else:
            value = value.upper()
            expected = PROJECT_KEY_RE if target_type == "project" else ISSUE_KEY_RE
            if not expected.match(value):
                await message.answer(t(f"watch_invalid_{target_type}"))
                return

        await _ask_events(message, state, target_type, value, value)

    @router.callback_query(EventToggleCallback.filter(), StateFilter(WatchStates.choosing_events))
    async def on_toggle(
        callback: CallbackQuery,
        callback_data: EventToggleCallback,
        state: FSMContext,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        data = await state.get_data()
        selection = set(data.get("selection") or ())
        selection.symmetric_difference_update({callback_data.key})
        await state.update_data(selection=sorted(selection))

        await callback.answer()
        await message.edit_reply_markup(reply_markup=event_checkbox_keyboard(selection))

    @router.callback_query(EventBulkCallback.filter(), StateFilter(WatchStates.choosing_events))
    async def on_bulk(
        callback: CallbackQuery,
        callback_data: EventBulkCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
        redis: JobEnqueuer,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        data = await state.get_data()
        selection = set(data.get("selection") or ())

        if callback_data.action in ("all", "none"):
            selection = (
                {option.key for option in event_options.EVENT_OPTIONS}
                if callback_data.action == "all"
                else set()
            )
            await state.update_data(selection=sorted(selection))
            await callback.answer()
            await message.edit_reply_markup(reply_markup=event_checkbox_keyboard(selection))
            return

        if not selection:
            await callback.answer(t("watch_no_events"), show_alert=True)
            return

        target_type = data.get("target_type")
        target_value = data.get("target_value")
        if not target_type or not target_value:
            await state.clear()
            await callback.answer(t("watch_state_lost"), show_alert=True)
            return

        events, field_allowlist, exclude_self = event_options.to_subscription(selection)
        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id, thread_id(message))
            if chat is None:
                await callback.answer(t("not_connected"), show_alert=True)
                return
            await subs_repo.upsert(
                session,
                chat_id=chat.id,
                target_type=str(target_type),
                target_value=str(target_value),
                label=data.get("label"),
                events=events,
                field_allowlist=field_allowlist,
                exclude_self=exclude_self,
            )

        await state.clear()
        await callback.answer()
        await message.answer(
            t(
                "watch_created",
                target=str(data.get("label") or target_value),
                summary=event_options.describe(selection),
            )
        )
        log.info("subscription_created", chat_id=message.chat.id, target_type=target_type)
        # The webhook filter is derived from subscriptions, so a new one may
        # widen it — otherwise this chat would never receive its events.
        await enqueue_webhook_sync(redis)

    @router.message(Command("watchlist"))
    async def cmd_watchlist(
        message: Message,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            items = await subs_repo.list_for_chat(session, chat.id)
            rendered = [describe_subscription(item) for item in items]

        if not rendered:
            await message.answer(t("watchlist_empty"))
            return
        await message.answer(t("watchlist_title") + "\n\n" + "\n\n".join(rendered))

    @router.message(Command("unwatch"))
    async def cmd_unwatch(
        message: Message,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            items = await subs_repo.list_for_chat(session, chat.id)
            options = [(item.id, item.display_name) for item in items]

        if not options:
            await message.answer(t("watchlist_empty"))
            return
        await message.answer(t("unwatch_pick"), reply_markup=unwatch_keyboard(options))

    @router.callback_query(UnwatchCallback.filter())
    async def on_unwatch(
        callback: CallbackQuery,
        callback_data: UnwatchCallback,
        session_factory: async_sessionmaker[AsyncSession],
        redis: JobEnqueuer,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id, thread_id(message))
            removed = False
            if chat is not None:
                removed = await subs_repo.remove(session, callback_data.subscription_id, chat.id)

        await callback.answer()
        await message.edit_text(t("unwatch_done") if removed else t("unwatch_missing"))
        if removed:
            await enqueue_webhook_sync(redis)

    return router


def classify_target(argument: str) -> tuple[str, str]:
    """`PROJ-1` -> issue, `PROJ` -> project, anything else -> JQL."""
    candidate = argument.strip()
    upper = candidate.upper()
    if ISSUE_KEY_RE.match(upper):
        return "issue", upper
    if PROJECT_KEY_RE.match(upper):
        return "project", upper
    return "jql", candidate


def describe_subscription(subscription: Subscription) -> str:
    """One /watchlist entry, in the same words the checkbox screen uses."""
    kind = {
        "project": "Проєкт",
        "issue": "Задача",
        "jql": "JQL",
        "filter": "Фільтр",
    }.get(subscription.target_type, subscription.target_type)

    title = subscription.label or subscription.target_value
    lines = [f"<b>{kind}:</b> <code>{title}</code>"]
    selection = event_options.from_subscription(
        list(subscription.events), subscription.field_allowlist, subscription.exclude_self
    )
    lines.append("Повідомляти про: " + event_options.describe(selection))
    if not subscription.enabled:
        lines.append("⏸ вимкнено")
    return "\n".join(lines)


async def _ask_events(
    message: Message,
    state: FSMContext,
    target_type: str,
    target_value: str,
    label: str,
) -> None:
    """Show the checkbox screen with the default selection pre-ticked."""
    selection = sorted(event_options.DEFAULT_SELECTION)
    await state.update_data(
        target_type=target_type,
        target_value=target_value,
        label=label if label != target_value else None,
        selection=selection,
    )
    await state.set_state(WatchStates.choosing_events)
    await message.answer(
        t("watch_choose_events", target=label),
        reply_markup=event_checkbox_keyboard(selection),
    )


async def _show_filters(
    message: Message,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    *,
    start_at: int,
    edit: bool = False,
) -> None:
    context = await resolve_context(message, settings, session_factory, http, announce=False)
    if context is None:
        await message.answer(t("not_connected"))
        return

    try:
        page = await context.client.search_filters(start_at=start_at, max_results=FILTERS_PAGE_SIZE)
    except (JiraError, AccountRevokedError) as exc:
        log.warning("watch_filters_failed", error=str(exc))
        await message.answer(t("error_generic"))
        return

    if not page.values:
        await message.answer(t("filters_empty"))
        return

    markup = watch_filters_keyboard(page, page_size=FILTERS_PAGE_SIZE)
    if edit:
        await message.edit_text(t("watch_pick_filter"), reply_markup=markup)
    else:
        await message.answer(t("watch_pick_filter"), reply_markup=markup)


async def _validate_jql(context: ChatContext, jql: str) -> list[str]:
    try:
        return await context.client.validate_jql(jql)
    except AccountRevokedError:
        return [t("account_revoked")]
    except JiraError as exc:
        return [str(exc)]
