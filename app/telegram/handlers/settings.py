"""/settings — chat preferences and per-subscription noise controls."""

from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.base import session_scope
from app.db.models import Chat, Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import subscriptions as subs_repo
from app.i18n import t
from app.logging_setup import get_logger
from app.pipeline.quiet import resolve_zone
from app.queue import JobEnqueuer, enqueue_webhook_sync
from app.telegram import card_fields, event_options
from app.telegram.handlers.deps import chat_payload
from app.telegram.keyboards import (
    CardFieldBulkCallback,
    CardFieldToggleCallback,
    EventBulkCallback,
    EventToggleCallback,
    SettingsCallback,
    SubscriptionSettingsCallback,
    card_fields_keyboard,
    event_checkbox_keyboard,
    settings_keyboard,
    subscription_list_keyboard,
    subscription_settings_keyboard,
)

log = get_logger(__name__)

QUIET_RE = re.compile(r"^\s*(\d{1,2})\s*[-–—:]\s*(\d{1,2})\s*$")

# Offered batching windows, cycled by the button.
BATCH_WINDOWS = (0, 300, 900, 3600)
BATCH_LABELS = {0: "миттєво", 300: "5 хв", 900: "15 хв", 3600: "1 год"}


def build() -> Router:
    router = Router(name="settings")

    @router.message(Command("settings"))
    async def cmd_settings(
        message: Message,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            text, markup = _render_chat_settings(chat)
        await message.answer(text, reply_markup=markup)

    @router.callback_query(SettingsCallback.filter())
    async def on_settings_action(
        callback: CallbackQuery,
        callback_data: SettingsCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        action = callback_data.action
        if action == "quiet":
            await state.set_state(SettingsStates.entering_quiet)
            await callback.answer()
            await message.answer(t("settings_quiet_prompt"))
            return
        if action == "timezone":
            await state.set_state(SettingsStates.entering_timezone)
            await callback.answer()
            await message.answer(t("settings_timezone_prompt"))
            return
        if action == "fields":
            async with session_scope(session_factory) as session:
                chat = await chats_repo.get_by_telegram_id(session, message.chat.id)
                selection = card_fields.selected(chat.card_fields if chat else None)
            await state.update_data(card_fields=selection)
            await state.set_state(SettingsStates.choosing_card_fields)
            await callback.answer()
            await message.answer(
                t("settings_card_fields_prompt"),
                reply_markup=card_fields_keyboard(selection),
            )
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id)
            if chat is None:
                await callback.answer(t("error_generic"), show_alert=True)
                return

            if action == "preview":
                await chats_repo.set_preview(session, chat, not chat.issue_preview_enabled)
                text, markup = _render_chat_settings(chat)
            elif action == "subs":
                items = await subs_repo.list_for_chat(session, chat.id)
                if not items:
                    await callback.answer(t("watchlist_empty"), show_alert=True)
                    return
                text = t("settings_pick_subscription")
                markup = subscription_list_keyboard(
                    [(item.id, item.display_name) for item in items]
                )
            elif action == "back":
                text, markup = _render_chat_settings(chat)
            else:
                await callback.answer()
                return

        await callback.answer()
        await message.edit_text(text, reply_markup=markup)

    @router.message(StateFilter(SettingsStates.entering_quiet), F.text)
    async def on_quiet_input(
        message: Message,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        raw = (message.text or "").strip().lower()
        parsed = parse_quiet_hours(raw)
        if parsed is None:
            await message.answer(t("settings_quiet_invalid"))
            return

        start, end = parsed
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            await chats_repo.set_quiet_hours(session, chat, start, end)
            text, markup = _render_chat_settings(chat)

        await state.clear()
        await message.answer(text, reply_markup=markup)

    @router.message(StateFilter(SettingsStates.entering_timezone), F.text)
    async def on_timezone_input(
        message: Message,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        candidate = (message.text or "").strip()
        if resolve_zone(candidate).key != candidate:
            await message.answer(t("settings_timezone_invalid"))
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            await chats_repo.set_timezone(session, chat, candidate)
            text, markup = _render_chat_settings(chat)

        await state.clear()
        await message.answer(text, reply_markup=markup)

    @router.callback_query(
        CardFieldToggleCallback.filter(), StateFilter(SettingsStates.choosing_card_fields)
    )
    async def on_card_field_toggle(
        callback: CallbackQuery,
        callback_data: CardFieldToggleCallback,
        state: FSMContext,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        data = await state.get_data()
        selection = set(data.get("card_fields") or ())
        selection.symmetric_difference_update({callback_data.key})
        await state.update_data(card_fields=sorted(selection))

        await callback.answer()
        await message.edit_reply_markup(reply_markup=card_fields_keyboard(selection))

    @router.callback_query(
        CardFieldBulkCallback.filter(), StateFilter(SettingsStates.choosing_card_fields)
    )
    async def on_card_field_bulk(
        callback: CallbackQuery,
        callback_data: CardFieldBulkCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        data = await state.get_data()
        selection = set(data.get("card_fields") or ())

        if callback_data.action in ("all", "none"):
            selection = (
                {field.key for field in card_fields.CARD_FIELDS}
                if callback_data.action == "all"
                else set()
            )
            await state.update_data(card_fields=sorted(selection))
            await callback.answer()
            await message.edit_reply_markup(reply_markup=card_fields_keyboard(selection))
            return

        chosen = card_fields.selected(sorted(selection))
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            await chats_repo.set_card_fields(session, chat, chosen)
            text, markup = _render_chat_settings(chat)

        await state.clear()
        await callback.answer()
        await message.answer(t("settings_card_fields_saved", summary=card_fields.describe(chosen)))
        await message.answer(text, reply_markup=markup)

    @router.callback_query(SubscriptionSettingsCallback.filter())
    async def on_subscription_action(
        callback: CallbackQuery,
        callback_data: SubscriptionSettingsCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
        redis: JobEnqueuer,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id)
            subscription = await subs_repo.get(session, callback_data.subscription_id)
            if chat is None or subscription is None or subscription.chat_id != chat.id:
                await callback.answer(t("unwatch_missing"), show_alert=True)
                return

            action = callback_data.action
            resynced = False
            if action == "self":
                await subs_repo.update_settings(
                    session, subscription, exclude_self=not subscription.exclude_self
                )
            elif action == "batch":
                await subs_repo.update_settings(
                    session,
                    subscription,
                    batch_window_sec=next_batch_window(subscription.batch_window_sec),
                )
            elif action == "fields":
                if subscription.field_allowlist is None:
                    await subs_repo.update_settings(
                        session, subscription, field_allowlist=list(subs_repo.IMPORTANT_FIELDS)
                    )
                else:
                    await subs_repo.update_settings(
                        session, subscription, clear_field_allowlist=True
                    )
            elif action == "events":
                # Reuse the same checkbox screen the /watch flow ends with.
                selection = event_options.from_subscription(
                    list(subscription.events),
                    subscription.field_allowlist,
                    subscription.exclude_self,
                )
                await state.update_data(
                    subscription_id=subscription.id, selection=sorted(selection)
                )
                await state.set_state(SettingsStates.choosing_events)
                await callback.answer()
                await message.answer(
                    t("settings_events_prompt", target=subscription.display_name),
                    reply_markup=event_checkbox_keyboard(selection),
                )
                return
            elif action == "custom":
                await state.update_data(subscription_id=subscription.id)
                await state.set_state(SettingsStates.entering_fields)
                await callback.answer()
                await message.answer(t("settings_fields_prompt"))
                return
            elif action == "toggle":
                await subs_repo.update_settings(
                    session, subscription, enabled=not subscription.enabled
                )
                # Resuming may need a webhook the current filter does not cover.
                resynced = True

            text, markup = _render_subscription(subscription)

        await callback.answer()
        await message.edit_text(text, reply_markup=markup)
        if resynced:
            await enqueue_webhook_sync(redis)

    @router.message(StateFilter(SettingsStates.entering_fields), F.text)
    async def on_fields_input(
        message: Message,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        data = await state.get_data()
        subscription_id = data.get("subscription_id")
        fields = [part.strip() for part in (message.text or "").split(",") if part.strip()]
        if not subscription_id or not fields:
            await message.answer(t("settings_fields_invalid"))
            return

        async with session_scope(session_factory) as session:
            subscription = await subs_repo.get(session, int(subscription_id))
            if subscription is None:
                await state.clear()
                await message.answer(t("unwatch_missing"))
                return
            await subs_repo.update_settings(session, subscription, field_allowlist=fields)
            text, markup = _render_subscription(subscription)

        await state.clear()
        await message.answer(text, reply_markup=markup)

    @router.callback_query(
        EventToggleCallback.filter(), StateFilter(SettingsStates.choosing_events)
    )
    async def on_event_toggle(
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

    @router.callback_query(EventBulkCallback.filter(), StateFilter(SettingsStates.choosing_events))
    async def on_event_bulk(
        callback: CallbackQuery,
        callback_data: EventBulkCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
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

        subscription_id = data.get("subscription_id")
        events, field_allowlist, exclude_self = event_options.to_subscription(selection)
        async with session_scope(session_factory) as session:
            subscription = (
                await subs_repo.get(session, int(subscription_id)) if subscription_id else None
            )
            if subscription is None:
                await state.clear()
                await callback.answer(t("unwatch_missing"), show_alert=True)
                return
            subscription.events = events
            await subs_repo.update_settings(
                session,
                subscription,
                exclude_self=exclude_self,
                field_allowlist=field_allowlist,
                clear_field_allowlist=field_allowlist is None,
            )
            text, markup = _render_subscription(subscription)

        await state.clear()
        await callback.answer()
        await message.answer(text, reply_markup=markup)

    return router


class SettingsStates(StatesGroup):
    entering_quiet = State()
    entering_timezone = State()
    entering_fields = State()
    choosing_events = State()
    choosing_card_fields = State()


def parse_quiet_hours(raw: str) -> tuple[int | None, int | None] | None:
    """`22-8` -> (22, 8); `off` clears the window; anything else is invalid."""
    if raw in {"off", "викл", "вимкнути", "-", "0"}:
        return (None, None)
    match = QUIET_RE.match(raw)
    if match is None:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
        return None
    return (start, end)


def next_batch_window(current: int) -> int:
    """Cycle through the offered windows."""
    try:
        index = BATCH_WINDOWS.index(current)
    except ValueError:
        return BATCH_WINDOWS[0]
    return BATCH_WINDOWS[(index + 1) % len(BATCH_WINDOWS)]


def _render_chat_settings(chat: Chat) -> tuple[str, InlineKeyboardMarkup]:
    quiet = (
        f"{chat.quiet_hours_start:02d}:00–{chat.quiet_hours_end:02d}:00"
        if chat.quiet_hours_start is not None and chat.quiet_hours_end is not None
        else "вимкнено"
    )
    text = t(
        "settings_chat",
        preview="увімкнено ✅" if chat.issue_preview_enabled else "вимкнено ⛔",
        fields=card_fields.describe(chat.card_fields),
        quiet=quiet,
        timezone=chat.timezone,
    )
    return text, settings_keyboard(preview_enabled=chat.issue_preview_enabled)


def _render_subscription(subscription: Subscription) -> tuple[str, InlineKeyboardMarkup]:
    fields = ", ".join(subscription.field_allowlist) if subscription.field_allowlist else "усі"
    text = t(
        "settings_subscription",
        target=subscription.target_value,
        events=", ".join(subscription.events),
        fields=fields,
        exclude_self="приховувати" if subscription.exclude_self else "показувати",
        batch=BATCH_LABELS.get(subscription.batch_window_sec, f"{subscription.batch_window_sec}с"),
        enabled="увімкнена" if subscription.enabled else "вимкнена",
    )
    return text, subscription_settings_keyboard(
        subscription.id,
        exclude_self=subscription.exclude_self,
        enabled=subscription.enabled,
    )
