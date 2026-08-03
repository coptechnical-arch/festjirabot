"""Quiet hours arithmetic, including midnight wrap and DST."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from app.pipeline.quiet import is_quiet, resolve_zone, seconds_until_end

KYIV = ZoneInfo("Europe/Kyiv")


def kyiv(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=KYIV)


# --- window detection ------------------------------------------------


def test_no_window_configured_is_never_quiet() -> None:
    assert not is_quiet(None, None, "Europe/Kyiv", now=kyiv(2026, 8, 3, 3))
    assert not is_quiet(22, None, "Europe/Kyiv", now=kyiv(2026, 8, 3, 23))


def test_equal_bounds_mean_no_window() -> None:
    assert not is_quiet(9, 9, "Europe/Kyiv", now=kyiv(2026, 8, 3, 9))


def test_daytime_window() -> None:
    assert is_quiet(9, 18, "Europe/Kyiv", now=kyiv(2026, 8, 3, 12))
    assert not is_quiet(9, 18, "Europe/Kyiv", now=kyiv(2026, 8, 3, 18))
    assert not is_quiet(9, 18, "Europe/Kyiv", now=kyiv(2026, 8, 3, 8, 59))


def test_window_wrapping_midnight() -> None:
    assert is_quiet(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 3, 23))
    assert is_quiet(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 4, 2))
    assert is_quiet(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 4, 7, 59))
    assert not is_quiet(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 4, 8))
    assert not is_quiet(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 4, 12))


def test_timezone_actually_matters() -> None:
    moment = datetime(2026, 8, 3, 23, 0, tzinfo=UTC)
    assert is_quiet(22, 8, "Europe/Kyiv", now=moment)  # 02:00 there
    assert is_quiet(22, 8, "UTC", now=moment)  # 23:00 there
    assert not is_quiet(22, 8, "America/New_York", now=moment)  # 19:00 there


def test_unknown_timezone_falls_back_to_the_default() -> None:
    assert resolve_zone("Mars/Olympus").key == "Europe/Kyiv"
    assert resolve_zone(None).key == "Europe/Kyiv"
    assert resolve_zone("UTC").key == "UTC"


# --- delay computation -----------------------------------------------


def test_no_delay_outside_the_window() -> None:
    assert seconds_until_end(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 3, 12)) == 0


def test_delay_until_the_morning() -> None:
    delay = seconds_until_end(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 3, 23))
    assert delay == 9 * 3600


def test_delay_after_midnight() -> None:
    delay = seconds_until_end(22, 8, "Europe/Kyiv", now=kyiv(2026, 8, 4, 6, 30))
    assert delay == 90 * 60


def test_delay_for_a_daytime_window() -> None:
    delay = seconds_until_end(9, 18, "Europe/Kyiv", now=kyiv(2026, 8, 3, 17))
    assert delay == 3600


def test_spring_forward_shortens_the_wait() -> None:
    """On 30 Mar 2025 Kyiv jumps 03:00 -> 04:00, so 22->8 is an hour shorter."""
    delay = seconds_until_end(22, 8, "Europe/Kyiv", now=kyiv(2025, 3, 29, 23))
    assert delay == 8 * 3600


def test_autumn_back_lengthens_the_wait() -> None:
    """On 26 Oct 2025 Kyiv repeats 03:00 -> 04:00 becomes 03:00 again."""
    delay = seconds_until_end(22, 8, "Europe/Kyiv", now=kyiv(2025, 10, 25, 23))
    assert delay == 10 * 3600


@pytest.mark.parametrize("hour", range(24))
def test_delay_is_positive_whenever_the_window_is_active(hour: int) -> None:
    now = kyiv(2026, 8, 3, hour)
    if is_quiet(22, 8, "Europe/Kyiv", now=now):
        assert seconds_until_end(22, 8, "Europe/Kyiv", now=now) > 0
    else:
        assert seconds_until_end(22, 8, "Europe/Kyiv", now=now) == 0


def test_naive_datetimes_are_treated_as_utc() -> None:
    naive = datetime(2026, 8, 3, 23, 0)  # 02:00 Kyiv
    assert is_quiet(22, 8, "Europe/Kyiv", now=naive)
