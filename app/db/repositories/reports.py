"""Storage for scheduled reports."""

from __future__ import annotations

from datetime import UTC, datetime, time
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ScheduledReport
from app.reports.scheduler import next_run_at

MAX_CONSECUTIVE_FAILURES = 3


async def create(
    session: AsyncSession,
    *,
    chat_id: int,
    name: str,
    source_type: str,
    source_value: str,
    frequency: str,
    at_time: time,
    timezone: str,
    day_of_week: int | None = None,
    day_of_month: int | None = None,
    max_issues: int = 20,
    notify_when_empty: bool = True,
) -> ScheduledReport:
    report = ScheduledReport(
        chat_id=chat_id,
        name=name,
        source_type=source_type,
        source_value=source_value,
        frequency=frequency,
        day_of_week=day_of_week,
        day_of_month=day_of_month,
        at_time=at_time,
        timezone=timezone,
        max_issues=max_issues,
        notify_when_empty=notify_when_empty,
        enabled=True,
        next_run_at=next_run_at(
            frequency=frequency,
            at_time=at_time,
            timezone=timezone,
            day_of_week=day_of_week,
            day_of_month=day_of_month,
        ),
    )
    session.add(report)
    await session.flush()
    return report


async def get(session: AsyncSession, report_id: int) -> ScheduledReport | None:
    return await session.get(ScheduledReport, report_id)


async def list_for_chat(session: AsyncSession, chat_id: int) -> list[ScheduledReport]:
    result = await session.execute(
        select(ScheduledReport)
        .where(ScheduledReport.chat_id == chat_id)
        .order_by(ScheduledReport.created_at)
    )
    return list(result.scalars().all())


async def due(session: AsyncSession, *, now: datetime | None = None) -> list[ScheduledReport]:
    """Enabled reports whose scheduled moment has arrived."""
    moment = now or datetime.now(UTC)
    result = await session.execute(
        select(ScheduledReport)
        .where(ScheduledReport.enabled.is_(True), ScheduledReport.next_run_at <= moment)
        .order_by(ScheduledReport.next_run_at)
    )
    return list(result.scalars().all())


async def reschedule(
    session: AsyncSession, report: ScheduledReport, *, ran_at: datetime | None = None
) -> datetime:
    """Move `next_run_at` forward after a run and clear the failure streak."""
    moment = ran_at or datetime.now(UTC)
    report.last_run_at = moment
    report.consecutive_failures = 0
    report.next_run_at = next_run_at(
        frequency=report.frequency,
        at_time=report.at_time,
        timezone=report.timezone,
        day_of_week=report.day_of_week,
        day_of_month=report.day_of_month,
        after=moment,
    )
    await session.flush()
    return report.next_run_at


async def record_failure(
    session: AsyncSession, report: ScheduledReport, *, ran_at: datetime | None = None
) -> bool:
    """Count a failed run; disables the report after three in a row.

    Returns True when the report was disabled by this failure.
    """
    moment = ran_at or datetime.now(UTC)
    report.consecutive_failures += 1
    report.last_run_at = moment
    report.next_run_at = next_run_at(
        frequency=report.frequency,
        at_time=report.at_time,
        timezone=report.timezone,
        day_of_week=report.day_of_week,
        day_of_month=report.day_of_month,
        after=moment,
    )
    disabled = report.consecutive_failures >= MAX_CONSECUTIVE_FAILURES
    if disabled:
        report.enabled = False
    await session.flush()
    return disabled


async def set_enabled(
    session: AsyncSession, report: ScheduledReport, enabled: bool
) -> ScheduledReport:
    report.enabled = enabled
    if enabled:
        report.consecutive_failures = 0
        report.next_run_at = next_run_at(
            frequency=report.frequency,
            at_time=report.at_time,
            timezone=report.timezone,
            day_of_week=report.day_of_week,
            day_of_month=report.day_of_month,
        )
    await session.flush()
    return report


async def remove(session: AsyncSession, report_id: int, chat_id: int) -> bool:
    result = cast(
        CursorResult[Any],
        await session.execute(
            delete(ScheduledReport).where(
                ScheduledReport.id == report_id, ScheduledReport.chat_id == chat_id
            )
        ),
    )
    return bool(result.rowcount)


async def remove_all_for_chat(session: AsyncSession, chat_id: int) -> int:
    result = cast(
        CursorResult[Any],
        await session.execute(delete(ScheduledReport).where(ScheduledReport.chat_id == chat_id)),
    )
    return int(result.rowcount or 0)
