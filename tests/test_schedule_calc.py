"""next_run_at across timezones, weekdays, month ends and DST."""

from __future__ import annotations

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.reports.scheduler import describe, next_run_at

KYIV = ZoneInfo("Europe/Kyiv")


def kyiv(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=KYIV)


def local(moment: datetime, zone: str = "Europe/Kyiv") -> datetime:
    return moment.astimezone(ZoneInfo(zone))


# --- daily -----------------------------------------------------------


def test_daily_report_later_today() -> None:
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 8, 3, 7),
    )
    assert local(run) == kyiv(2026, 8, 3, 9)


def test_daily_report_rolls_to_tomorrow_once_the_time_has_passed() -> None:
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 8, 3, 9, 0),
    )
    assert local(run) == kyiv(2026, 8, 4, 9)


def test_result_is_utc() -> None:
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 8, 3, 7),
    )
    assert run.tzinfo is UTC
    assert run.hour == 6  # Kyiv is UTC+3 in August


def test_timezone_is_honoured() -> None:
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="America/New_York",
        after=datetime(2026, 8, 3, 6, 0, tzinfo=UTC),
    )
    assert local(run, "America/New_York").hour == 9


# --- weekly ----------------------------------------------------------


def test_weekly_report_finds_the_next_matching_weekday() -> None:
    # 3 Aug 2026 is a Monday; asking for Thursday (4).
    run = next_run_at(
        frequency="weekly",
        at_time=time(10, 0),
        timezone="Europe/Kyiv",
        day_of_week=4,
        after=kyiv(2026, 8, 3, 12),
    )
    assert local(run) == kyiv(2026, 8, 6, 10)


def test_weekly_report_today_before_the_time() -> None:
    run = next_run_at(
        frequency="weekly",
        at_time=time(18, 0),
        timezone="Europe/Kyiv",
        day_of_week=1,
        after=kyiv(2026, 8, 3, 9),
    )
    assert local(run) == kyiv(2026, 8, 3, 18)


def test_weekly_report_today_after_the_time_waits_a_week() -> None:
    run = next_run_at(
        frequency="weekly",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        day_of_week=1,
        after=kyiv(2026, 8, 3, 10),
    )
    assert local(run) == kyiv(2026, 8, 10, 9)


def test_weekly_defaults_to_monday_without_a_weekday() -> None:
    run = next_run_at(
        frequency="weekly",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 8, 4, 10),
    )
    assert local(run).isoweekday() == 1


# --- monthly ---------------------------------------------------------


def test_monthly_report_this_month() -> None:
    run = next_run_at(
        frequency="monthly",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        day_of_month=15,
        after=kyiv(2026, 8, 3, 12),
    )
    assert local(run) == kyiv(2026, 8, 15, 9)


def test_monthly_report_rolls_into_the_next_month() -> None:
    run = next_run_at(
        frequency="monthly",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        day_of_month=1,
        after=kyiv(2026, 8, 1, 10),
    )
    assert local(run) == kyiv(2026, 9, 1, 9)


def test_monthly_report_crosses_the_year_boundary() -> None:
    run = next_run_at(
        frequency="monthly",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        day_of_month=5,
        after=kyiv(2026, 12, 20, 10),
    )
    assert local(run) == kyiv(2027, 1, 5, 9)


def test_day_of_month_is_capped_so_february_still_works() -> None:
    run = next_run_at(
        frequency="monthly",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        day_of_month=31,
        after=kyiv(2026, 2, 1, 10),
    )
    assert local(run).day == 28


# --- DST -------------------------------------------------------------


def test_time_survives_spring_forward() -> None:
    """Kyiv jumps 03:00 -> 04:00 on 29 Mar 2026; 09:00 is unaffected."""
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 3, 28, 12),
    )
    assert local(run) == kyiv(2026, 3, 29, 9)
    assert run.hour == 6  # UTC+3 after the switch


def test_a_skipped_local_time_moves_forward() -> None:
    """03:30 does not exist on the spring-forward night."""
    run = next_run_at(
        frequency="daily",
        at_time=time(3, 30),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 3, 29, 1),
    )
    assert run > datetime(2026, 3, 29, 0, 0, tzinfo=UTC)
    # It exists as a real instant, whatever the wall clock says.
    assert local(run).date() == datetime(2026, 3, 29).date()


def test_time_survives_autumn_back() -> None:
    """Kyiv repeats 03:00 -> 04:00 on 25 Oct 2026."""
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="Europe/Kyiv",
        after=kyiv(2026, 10, 24, 12),
    )
    assert local(run) == kyiv(2026, 10, 25, 9)
    assert run.hour == 7  # UTC+2 after the switch


def test_consecutive_runs_are_exactly_one_day_apart_in_local_time() -> None:
    moment = kyiv(2026, 3, 27, 10)
    for _ in range(5):
        run = next_run_at(
            frequency="daily", at_time=time(9, 0), timezone="Europe/Kyiv", after=moment
        )
        assert local(run).hour == 9
        moment = run


# --- misc ------------------------------------------------------------


def test_unknown_frequency_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported frequency"):
        next_run_at(frequency="hourly", at_time=time(9, 0), timezone="UTC")


def test_unknown_timezone_falls_back_without_raising() -> None:
    run = next_run_at(
        frequency="daily",
        at_time=time(9, 0),
        timezone="Mars/Olympus",
        after=kyiv(2026, 8, 3, 7),
    )
    assert local(run) == kyiv(2026, 8, 3, 9)


def test_next_run_is_always_in_the_future() -> None:
    now = datetime.now(UTC)
    run = next_run_at(frequency="daily", at_time=time(0, 0), timezone="Europe/Kyiv")
    assert run > now


@pytest.mark.parametrize(
    ("frequency", "dow", "dom", "expected"),
    [
        ("daily", None, None, "щоденний"),
        ("weekly", 1, None, "щотижня, понеділок"),
        ("weekly", 7, None, "щотижня, неділя"),
        ("monthly", None, 15, "щомісяця, 15 числа"),
    ],
)
def test_descriptions(frequency: str, dow: int | None, dom: int | None, expected: str) -> None:
    assert describe(frequency, dow, dom) == expected
