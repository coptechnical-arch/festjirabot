"""When a scheduled report runs next.

All arithmetic happens on local wall-clock time in the report's own timezone
and is converted to UTC at the end, so a 09:00 daily report stays at 09:00
across daylight-saving changes.

Two edge cases the standard library will not decide for us:

* the local time does not exist (spring forward skipped it) — the run moves
  forward to the first valid instant;
* the local time exists twice (autumn back) — the earlier of the two is used,
  which keeps the report from being skipped.

Pure functions, no I/O.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.pipeline.quiet import resolve_zone

FREQUENCIES = ("daily", "weekly", "monthly")
MAX_DAY_OF_MONTH = 28  # every month has one, so no report can be skipped


def next_run_at(
    *,
    frequency: str,
    at_time: time,
    timezone: str,
    day_of_week: int | None = None,
    day_of_month: int | None = None,
    after: datetime | None = None,
) -> datetime:
    """First moment strictly after `after` matching the schedule, in UTC."""
    zone = resolve_zone(timezone)
    moment = (after or datetime.now(UTC)).astimezone(zone)

    candidate = _naive_combine(moment, at_time)
    if frequency == "daily":
        if _to_utc(candidate, zone) <= moment:
            candidate += timedelta(days=1)
    elif frequency == "weekly":
        target = _normalize_dow(day_of_week)
        # isoweekday(): Monday = 1 ... Sunday = 7, matching day_of_week.
        delta = (target - candidate.isoweekday()) % 7
        candidate += timedelta(days=delta)
        if _to_utc(candidate, zone) <= moment:
            candidate += timedelta(days=7)
    elif frequency == "monthly":
        target = _normalize_dom(day_of_month)
        candidate = candidate.replace(
            day=min(target, monthrange(candidate.year, candidate.month)[1])
        )
        if _to_utc(candidate, zone) <= moment:
            candidate = _add_month(candidate, target)
    else:
        raise ValueError(f"unsupported frequency: {frequency}")

    return _to_utc(candidate, zone)


def describe(frequency: str, day_of_week: int | None, day_of_month: int | None) -> str:
    """Human wording for the report header."""
    if frequency == "daily":
        return "щоденний"
    if frequency == "weekly":
        return f"щотижня, {_WEEKDAYS[_normalize_dow(day_of_week) - 1]}"
    return f"щомісяця, {_normalize_dom(day_of_month)} числа"


_WEEKDAYS = (
    "понеділок",
    "вівторок",
    "середа",
    "четвер",
    "п'ятниця",
    "субота",
    "неділя",
)


def _naive_combine(moment: datetime, at_time: time) -> datetime:
    """Today's date with the requested wall-clock time, tz dropped."""
    return datetime.combine(moment.date(), at_time.replace(tzinfo=None))


def _add_month(candidate: datetime, target_day: int) -> datetime:
    year = candidate.year + (candidate.month // 12)
    month = candidate.month % 12 + 1
    day = min(target_day, monthrange(year, month)[1])
    return candidate.replace(year=year, month=month, day=day)


def _normalize_dow(day_of_week: int | None) -> int:
    if day_of_week is None:
        return 1
    return min(max(int(day_of_week), 1), 7)


def _normalize_dom(day_of_month: int | None) -> int:
    if day_of_month is None:
        return 1
    return min(max(int(day_of_month), 1), MAX_DAY_OF_MONTH)


def _to_utc(naive_local: datetime, zone: ZoneInfo) -> datetime:
    """Attach the zone, resolving gaps and folds explicitly."""
    local = naive_local.replace(tzinfo=zone)
    # A time skipped by a spring-forward transition round-trips to something
    # else; step forward until it survives the conversion.
    if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != naive_local:
        for minutes in range(15, 24 * 60 + 1, 15):
            shifted = (naive_local + timedelta(minutes=minutes)).replace(tzinfo=zone)
            if shifted.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == (
                naive_local + timedelta(minutes=minutes)
            ):
                return shifted.astimezone(UTC)
    # fold=0 picks the first occurrence of an ambiguous local time.
    return local.replace(fold=0).astimezone(UTC)
