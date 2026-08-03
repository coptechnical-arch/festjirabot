"""Quiet hours.

A chat can silence notifications for a nightly window expressed in its own
timezone. Windows may wrap midnight (22 -> 8), and the timezone is resolved
with `zoneinfo`, so DST shifts are handled by the standard library.

Pure functions: the caller supplies "now" and gets back a decision plus how
long to wait.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.logging_setup import get_logger

log = get_logger(__name__)

DEFAULT_TIMEZONE = "Europe/Kyiv"


def resolve_zone(name: str | None) -> ZoneInfo:
    """Timezone by name, falling back to the default on anything unusable."""
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown_timezone", timezone=name)
        return ZoneInfo(DEFAULT_TIMEZONE)


def is_quiet(
    start_hour: int | None,
    end_hour: int | None,
    timezone: str | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Is the chat inside its quiet window right now?"""
    if start_hour is None or end_hour is None or start_hour == end_hour:
        return False

    local = _local_now(timezone, now)
    hour = local.hour
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    # Wraps midnight, e.g. 22 -> 8.
    return hour >= start_hour or hour < end_hour


def seconds_until_end(
    start_hour: int | None,
    end_hour: int | None,
    timezone: str | None,
    *,
    now: datetime | None = None,
) -> int:
    """Seconds until the quiet window closes; 0 when it is not active.

    Computed on local wall-clock time and converted back, so a DST change
    inside the window shifts the deadline correctly.
    """
    if not is_quiet(start_hour, end_hour, timezone, now=now):
        return 0

    zone = resolve_zone(timezone)
    local = _local_now(timezone, now)
    end = local.replace(hour=int(end_hour or 0), minute=0, second=0, microsecond=0)
    if end <= local:
        end += timedelta(days=1)
    # Re-anchor to the zone so the UTC delta reflects any offset change.
    end = end.replace(tzinfo=zone)
    delta = end.astimezone(UTC) - local.astimezone(UTC)
    return max(int(delta.total_seconds()), 0)


def _local_now(timezone: str | None, now: datetime | None) -> datetime:
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(resolve_zone(timezone))
