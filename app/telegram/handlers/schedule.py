"""/schedule and /schedules — recurring reports.

The creation dialog walks: source (JQL or saved filter) -> name -> frequency
-> day -> time -> issue limit. JQL is validated against Jira before anything
is stored, so a broken query cannot silently produce a dead report.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import time

import httpx
from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.models import ScheduledReport
from app.db.repositories import chats as chats_repo
from app.db.repositories import reports as reports_repo
from app.i18n import t
from app.jira.client import JiraError
from app.jira.schemas import FilterSummary
from app.jira.tokens import AccountRevokedError
from app.logging_setup import get_logger
from app.reports.runner import run_report
from app.reports.scheduler import describe
from app.telegram.handlers.deps import chat_payload, thread_id
from app.telegram.handlers.jira_deps import ChatContext, resolve_context
from app.telegram.keyboards import (
    FrequencyCallback,
    ReportActionCallback,
    ScheduleSourceCallback,
    WeekdayCallback,
    frequency_keyboard,
    report_actions_keyboard,
    schedule_source_keyboard,
    weekday_keyboard,
)
from app.telegram.sender import TelegramSender

log = get_logger(__name__)

TIME_RE = re.compile(r"^\s*(\d{1,2})[:.\s](\d{2})\s*$")
MAX_ISSUES_LIMIT = 100


class ScheduleStates(StatesGroup):
    choosing_source = State()
    entering_jql = State()
    entering_name = State()
    choosing_frequency = State()
    choosing_weekday = State()
    entering_day_of_month = State()
    entering_time = State()
    entering_max_issues = State()


def build() -> Router:
    router = Router(name="schedule")

    @router.message(Command("schedule"))
    async def cmd_schedule(
        message: Message,
        state: FSMContext,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        context = await resolve_context(message, settings, session_factory, http)
        if context is None:
            return
        await state.set_state(ScheduleStates.choosing_source)
        await message.answer(t("schedule_source_prompt"), reply_markup=schedule_source_keyboard())

    @router.callback_query(
        ScheduleSourceCallback.filter(), StateFilter(ScheduleStates.choosing_source)
    )
    async def on_source(
        callback: CallbackQuery,
        callback_data: ScheduleSourceCallback,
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
        if callback_data.source == "jql":
            await state.update_data(source_type="jql")
            await state.set_state(ScheduleStates.entering_jql)
            await message.answer(t("schedule_jql_prompt"))
            return

        context = await resolve_context(message, settings, session_factory, http, announce=False)
        if context is None:
            await state.clear()
            await message.answer(t("not_connected"))
            return
        try:
            page = await context.client.search_filters(max_results=10)
        except (JiraError, AccountRevokedError):
            await message.answer(t("error_generic"))
            return
        if not page.values:
            await message.answer(t("filters_empty"))
            return

        await state.update_data(source_type="filter")
        await state.set_state(ScheduleStates.entering_jql)
        await message.answer(
            t("schedule_filter_prompt"),
            reply_markup=_filters_markup(page.values),
        )

    @router.callback_query(StateFilter(ScheduleStates.entering_jql), F.data.startswith("schedflt:"))
    async def on_filter_chosen(
        callback: CallbackQuery,
        state: FSMContext,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message) or callback.data is None:
            await callback.answer()
            return
        filter_id = callback.data.split(":", 1)[1]
        await state.update_data(source_type="filter", source_value=filter_id)
        await state.set_state(ScheduleStates.entering_name)
        await callback.answer()
        await message.answer(t("schedule_name_prompt"))

    @router.message(StateFilter(ScheduleStates.entering_jql), F.text)
    async def on_jql(
        message: Message,
        state: FSMContext,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        jql = (message.text or "").strip()
        context = await resolve_context(message, settings, session_factory, http)
        if context is None:
            await state.clear()
            return

        errors = await _validate(context, jql)
        if errors:
            await message.answer(t("jql_invalid", errors="\n".join(f"• {e}" for e in errors)))
            return

        await state.update_data(source_type="jql", source_value=jql)
        await state.set_state(ScheduleStates.entering_name)
        await message.answer(t("schedule_name_prompt"))

    @router.message(StateFilter(ScheduleStates.entering_name), F.text)
    async def on_name(message: Message, state: FSMContext) -> None:
        name = (message.text or "").strip()[:80]
        if not name:
            await message.answer(t("schedule_name_prompt"))
            return
        await state.update_data(name=name)
        await state.set_state(ScheduleStates.choosing_frequency)
        await message.answer(t("schedule_frequency_prompt"), reply_markup=frequency_keyboard())

    @router.callback_query(FrequencyCallback.filter())
    async def on_frequency(
        callback: CallbackQuery,
        callback_data: FrequencyCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        await state.update_data(frequency=callback_data.frequency)
        await callback.answer()

        if callback_data.frequency == "weekly":
            await state.set_state(ScheduleStates.choosing_weekday)
            await message.answer(t("schedule_dow_prompt"), reply_markup=weekday_keyboard())
            return
        if callback_data.frequency == "monthly":
            await state.set_state(ScheduleStates.entering_day_of_month)
            await message.answer(t("schedule_dom_prompt"))
            return

        await _ask_time(message, state, session_factory)

    @router.callback_query(WeekdayCallback.filter())
    async def on_weekday(
        callback: CallbackQuery,
        callback_data: WeekdayCallback,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return
        await state.update_data(day_of_week=callback_data.day)
        await callback.answer()
        await _ask_time(message, state, session_factory)

    @router.message(StateFilter(ScheduleStates.entering_day_of_month), F.text)
    async def on_day_of_month(
        message: Message,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        raw = (message.text or "").strip()
        if not raw.isdigit() or not 1 <= int(raw) <= 28:
            await message.answer(t("schedule_dom_invalid"))
            return
        await state.update_data(day_of_month=int(raw))
        await _ask_time(message, state, session_factory)

    @router.message(StateFilter(ScheduleStates.entering_time), F.text)
    async def on_time(message: Message, state: FSMContext) -> None:
        parsed = parse_time((message.text or "").strip())
        if parsed is None:
            await message.answer(t("schedule_time_invalid"))
            return
        await state.update_data(at_time=parsed.isoformat())
        await state.set_state(ScheduleStates.entering_max_issues)
        await message.answer(t("schedule_max_prompt"))

    @router.message(StateFilter(ScheduleStates.entering_max_issues), F.text)
    async def on_max_issues(
        message: Message,
        state: FSMContext,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        raw = (message.text or "").strip()
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_ISSUES_LIMIT:
            await message.answer(t("schedule_max_invalid"))
            return

        data = await state.get_data()
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            report = await reports_repo.create(
                session,
                chat_id=chat.id,
                name=str(data["name"]),
                source_type=str(data["source_type"]),
                source_value=str(data["source_value"]),
                frequency=str(data["frequency"]),
                at_time=time.fromisoformat(str(data["at_time"])),
                timezone=chat.timezone,
                day_of_week=data.get("day_of_week"),
                day_of_month=data.get("day_of_month"),
                max_issues=int(raw),
            )
            summary = t(
                "schedule_created",
                name=report.name,
                next_run=_format_next_run(report),
                timezone=report.timezone,
            )

        await state.clear()
        await message.answer(summary)
        log.info("report_created", chat_id=message.chat.id)

    @router.message(Command("schedules"))
    async def cmd_schedules(
        message: Message,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            items = await reports_repo.list_for_chat(session, chat.id)
            rendered = [(describe_report(report), report.id) for report in items]

        if not rendered:
            await message.answer(t("schedules_empty"))
            return

        await message.answer(t("schedules_title"))
        for text, report_id in rendered:
            await message.answer(text, reply_markup=report_actions_keyboard(report_id))

    @router.callback_query(ReportActionCallback.filter())
    async def on_report_action(
        callback: CallbackQuery,
        callback_data: ReportActionCallback,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        sender: TelegramSender | None = None,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await callback.answer()
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id, thread_id(message))
            report = await reports_repo.get(session, callback_data.report_id)
            if chat is None or report is None or report.chat_id != chat.id:
                await callback.answer(t("schedule_missing"), show_alert=True)
                return

            if callback_data.action == "delete":
                await reports_repo.remove(session, report.id, chat.id)
                await callback.answer()
                await message.edit_text(t("schedule_deleted"))
                return

            if callback_data.action == "toggle":
                await reports_repo.set_enabled(session, report, not report.enabled)
                text = describe_report(report)
                await callback.answer(
                    t("schedule_enabled") if report.enabled else t("schedule_disabled")
                )
                await message.edit_text(text, reply_markup=report_actions_keyboard(report.id))
                return

        # "Send now" runs the report without touching its schedule.
        await callback.answer(t("schedule_running"))
        await run_report(
            callback_data.report_id,
            settings=settings,
            session_factory=session_factory,
            http=http,
            sender=sender or _MessageSender(message),  # type: ignore[arg-type]
            reschedule=False,
        )

    return router


class _MessageSender:
    """Fallback sender used when a handler has no shared TelegramSender."""

    def __init__(self, message: Message) -> None:
        self._message = message

    async def send_message(self, chat_id: int, text: str, **_: object) -> object:
        from app.telegram.sender import SendResult, SendStatus

        sent = await self._message.answer(text)
        return SendResult(SendStatus.SENT, message_id=sent.message_id)


def parse_time(raw: str) -> time | None:
    """`09:30`, `9.30` or `9 30` -> time(9, 30)."""
    match = TIME_RE.match(raw)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


def describe_report(report: ScheduledReport) -> str:
    source = (
        report.source_value if report.source_type == "jql" else f"фільтр #{report.source_value}"
    )
    return t(
        "schedule_item",
        name=report.name,
        state="" if report.enabled else " ⏸",
        cadence=describe(report.frequency, report.day_of_week, report.day_of_month).capitalize(),
        at_time=report.at_time.strftime("%H:%M"),
        timezone=report.timezone,
        source=source[:120],
        next_run=_format_next_run(report),
    )


def _format_next_run(report: ScheduledReport) -> str:
    from app.pipeline.quiet import resolve_zone

    local = report.next_run_at.astimezone(resolve_zone(report.timezone))
    return local.strftime("%d.%m %H:%M")


async def _ask_time(
    message: Message,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, message.chat.id, thread_id(message))
        timezone = chat.timezone if chat else "Europe/Kyiv"
    await state.set_state(ScheduleStates.entering_time)
    await message.answer(t("schedule_time_prompt", timezone=timezone))


async def _validate(context: ChatContext, jql: str) -> list[str]:
    try:
        return await context.client.validate_jql(jql)
    except AccountRevokedError:
        return [t("account_revoked")]
    except JiraError as exc:
        return [str(exc)]


def _filters_markup(values: Sequence[FilterSummary]) -> InlineKeyboardMarkup:
    """Saved filters as buttons; the id travels in the callback payload."""
    rows = [
        [
            InlineKeyboardButton(
                text=value.name if len(value.name) <= 40 else value.name[:39] + "…",
                callback_data=f"schedflt:{value.id}",
            )
        ]
        for value in values
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)
