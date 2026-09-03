"""Executing scheduled reports.

A cron job ticks once a minute, picks the reports whose moment has come and
enqueues one job per report. Each run is independent: a broken JQL or a
revoked token disables that report after three consecutive failures and never
takes the loop down with it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.models import ScheduledReport
from app.db.repositories import reports as reports_repo
from app.i18n import t
from app.jira.client import JiraClient, JiraError, JiraPermissionError
from app.jira.schemas import DEFAULT_ISSUE_FIELDS
from app.jira.tokens import AccountRevokedError, DbTokenProvider
from app.logging_setup import get_logger
from app.reports.scheduler import describe
from app.telegram.sender import TelegramSender

log = get_logger(__name__)


@dataclass(slots=True)
class ReportRun:
    report_id: int
    status: str  # sent | empty | skipped | failed | disabled
    issues: int = 0
    error: str | None = None


async def due_report_ids(
    session_factory: async_sessionmaker[AsyncSession], *, now: datetime | None = None
) -> list[int]:
    async with session_scope(session_factory) as session:
        return [report.id for report in await reports_repo.due(session, now=now)]


async def run_report(
    report_id: int,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    sender: TelegramSender,
    reschedule: bool = True,
) -> ReportRun:
    """Execute one report and post it. Never raises."""
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        if report is None:
            return ReportRun(report_id, "skipped", error="missing")
        snapshot = _Snapshot.of(report)

    if snapshot.account_id is None:
        log.info("report_skipped_disconnected", report_id=report_id)
        return await _fail(
            report_id,
            session_factory,
            sender,
            snapshot,
            reason=t("report_not_connected"),
            reschedule=reschedule,
        )

    client = JiraClient(
        http,
        settings,
        DbTokenProvider(snapshot.account_id, session_factory, http, settings),
        cloud_id=snapshot.cloud_id,
    )

    try:
        jql = await _resolve_jql(client, snapshot)
        page = await client.search_issues(
            jql, fields=list(DEFAULT_ISSUE_FIELDS), max_results=snapshot.max_issues
        )
    except AccountRevokedError:
        return await _fail(
            report_id,
            session_factory,
            sender,
            snapshot,
            reason=t("account_revoked"),
            reschedule=reschedule,
        )
    except JiraPermissionError:
        return await _fail(
            report_id,
            session_factory,
            sender,
            snapshot,
            reason=t("jira_forbidden"),
            reschedule=reschedule,
        )
    except JiraError as exc:
        return await _fail(
            report_id,
            session_factory,
            sender,
            snapshot,
            reason=t("report_query_failed", reason=str(exc)),
            reschedule=reschedule,
        )

    issues = page.issues
    if not issues and not snapshot.notify_when_empty:
        log.info("report_empty_silent", report_id=report_id)
        await _mark_ran(report_id, session_factory, reschedule=reschedule)
        return ReportRun(report_id, "empty")

    # Imported here so the renderer stays a leaf dependency of this module.
    from app.telegram.renderers import issue_list

    text = issue_list(
        issues,
        snapshot.site_url or settings.jira_site_url,
        title=snapshot.name,
        subtitle=f"{_today_label(snapshot.timezone)}, {snapshot.cadence}",
        total=len(issues),
        group_by_status=True,
    )
    await sender.send_message(
        snapshot.telegram_chat_id, text, message_thread_id=snapshot.message_thread_id
    )
    await _mark_ran(report_id, session_factory, reschedule=reschedule)
    log.info("report_sent", report_id=report_id, issues=len(issues))
    return ReportRun(report_id, "sent" if issues else "empty", issues=len(issues))


@dataclass(slots=True)
class _Snapshot:
    """Report fields copied out before any network call."""

    name: str
    source_type: str
    source_value: str
    max_issues: int
    notify_when_empty: bool
    timezone: str
    cadence: str
    telegram_chat_id: int
    message_thread_id: int
    account_id: int | None
    cloud_id: str | None
    site_url: str

    @classmethod
    def of(cls, report: ScheduledReport) -> _Snapshot:
        return cls(
            name=report.name,
            source_type=report.source_type,
            source_value=report.source_value,
            max_issues=report.max_issues,
            notify_when_empty=report.notify_when_empty,
            timezone=report.timezone,
            cadence=describe(report.frequency, report.day_of_week, report.day_of_month),
            telegram_chat_id=report.chat.telegram_chat_id,
            message_thread_id=report.chat.message_thread_id,
            account_id=report.chat.jira_account_id,
            cloud_id=report.chat.jira_account.cloud_id if report.chat.jira_account else None,
            site_url=(report.chat.jira_account.site_url or "") if report.chat.jira_account else "",
        )


async def _resolve_jql(client: JiraClient, snapshot: _Snapshot) -> str:
    """A saved filter contributes its JQL; a JQL source is used as is."""
    if snapshot.source_type == "filter":
        saved = await client.get_filter(snapshot.source_value)
        if not saved.jql:
            raise JiraError("filter has no JQL")
        return saved.jql
    return snapshot.source_value


async def _mark_ran(
    report_id: int,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    reschedule: bool,
) -> None:
    if not reschedule:
        return
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        if report is not None:
            await reports_repo.reschedule(session, report)


async def _fail(
    report_id: int,
    session_factory: async_sessionmaker[AsyncSession],
    sender: TelegramSender,
    snapshot: _Snapshot,
    *,
    reason: str,
    reschedule: bool,
) -> ReportRun:
    """Tell the chat what went wrong; three strikes disable the report."""
    disabled = False
    if reschedule:
        async with session_scope(session_factory) as session:
            report = await reports_repo.get(session, report_id)
            if report is not None:
                disabled = await reports_repo.record_failure(session, report)

    message = t("report_failed", name=snapshot.name, reason=reason)
    if disabled:
        message += "\n\n" + t("report_disabled_after_failures")
    await sender.send_message(
        snapshot.telegram_chat_id, message, message_thread_id=snapshot.message_thread_id
    )

    log.warning("report_failed", report_id=report_id, disabled=disabled)
    return ReportRun(report_id, "disabled" if disabled else "failed", error=reason)


def _today_label(timezone: str) -> str:
    from app.pipeline.quiet import resolve_zone

    today = datetime.now(UTC).astimezone(resolve_zone(timezone))
    return f"{today.day} {_MONTHS[today.month - 1]}"


_MONTHS = (
    "січня",
    "лютого",
    "березня",
    "квітня",
    "травня",
    "червня",
    "липня",
    "серпня",
    "вересня",
    "жовтня",
    "листопада",
    "грудня",
)
