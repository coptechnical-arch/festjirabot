"""/schedule and /schedules through the dispatcher."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Any

import httpx
import pytest
import respx
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select

from app.config import Settings
from app.db.base import session_scope
from app.db.models import ScheduledReport
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import reports as reports_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.telegram.bot import create_dispatcher, feed_update
from app.telegram.handlers.schedule import parse_time
from app.telegram.keyboards import (
    FrequencyCallback,
    ReportActionCallback,
    ScheduleSourceCallback,
    WeekdayCallback,
)
from tests.conftest import requires_db
from tests.telegram_utils import RecordingSession, callback_update, make_bot, message_update

pytestmark = requires_db

CHAT_ID = 100


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


@pytest.fixture
async def bot_env(settings: Settings, session_factory: Any) -> Any:
    session = RecordingSession()
    bot = make_bot(session)
    async with httpx.AsyncClient() as http:
        dispatcher = create_dispatcher(
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=FakeRedis(),  # type: ignore[arg-type]
            storage=MemoryStorage(),
        )
        yield dispatcher, bot, session
    await bot.session.close()


async def _connect(session_factory: Any) -> int:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=CHAT_ID, chat_type="private", title=None
        )
        account = await accounts_repo.upsert(
            session,
            profile=AtlassianProfile("acc-1", "Марія", None, None),
            tokens=TokenSet(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=("read:jira-work",),
            ),
            cloud_id="cloud-id-123",
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=200
        )
        return chat.id


async def _reports(session_factory: Any) -> list[ScheduledReport]:
    async with session_scope(session_factory) as session:
        return list((await session.execute(select(ScheduledReport))).scalars().all())


def _mock_valid_jql(settings: Settings) -> None:
    respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(200, json={"queries": [{"query": "ok"}]})
    )


async def _walk_to_creation(
    dispatcher: Any, bot: Any, *, frequency: str = "daily", start_id: int = 1
) -> None:
    """Source -> JQL -> name -> frequency, stopping before the time prompt."""
    await feed_update(
        dispatcher, bot, message_update("/schedule", update_id=start_id).model_dump(mode="json")
    )
    await feed_update(
        dispatcher,
        bot,
        callback_update(
            ScheduleSourceCallback(source="jql").pack(), update_id=start_id + 1
        ).model_dump(mode="json"),
    )
    await feed_update(
        dispatcher,
        bot,
        message_update("project = FEST", update_id=start_id + 2).model_dump(mode="json"),
    )
    await feed_update(
        dispatcher,
        bot,
        message_update("Ранковий дайджест", update_id=start_id + 3).model_dump(mode="json"),
    )
    await feed_update(
        dispatcher,
        bot,
        callback_update(
            FrequencyCallback(frequency=frequency).pack(), update_id=start_id + 4
        ).model_dump(mode="json"),
    )


# --- pure helpers ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("09:30", time(9, 30)), ("9:05", time(9, 5)), ("9.30", time(9, 30)), ("23:59", time(23, 59))],
)
def test_time_parsing(raw: str, expected: time) -> None:
    assert parse_time(raw) == expected


@pytest.mark.parametrize("raw", ["", "abc", "25:00", "9:60", "9", "09-30"])
def test_invalid_time_input(raw: str) -> None:
    assert parse_time(raw) is None


# --- creation --------------------------------------------------------


async def test_schedule_requires_a_connection(bot_env: Any) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(dispatcher, bot, message_update("/schedule").model_dump(mode="json"))
    assert "не підключений" in session.texts[0]


@respx.mock
async def test_daily_report_is_created(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    _mock_valid_jql(settings)

    await _walk_to_creation(dispatcher, bot)
    await feed_update(dispatcher, bot, message_update("09:30", update_id=6).model_dump(mode="json"))
    await feed_update(dispatcher, bot, message_update("15", update_id=7).model_dump(mode="json"))

    reports = await _reports(session_factory)
    assert len(reports) == 1
    report = reports[0]
    assert report.name == "Ранковий дайджест"
    assert report.source_type == "jql"
    assert report.source_value == "project = FEST"
    assert report.frequency == "daily"
    assert report.at_time == time(9, 30)
    assert report.max_issues == 15
    assert report.next_run_at > datetime.now(UTC)
    assert "створено" in session.texts[-1]


@respx.mock
async def test_weekly_report_asks_for_a_weekday(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    _mock_valid_jql(settings)

    await _walk_to_creation(dispatcher, bot, frequency="weekly")
    assert "день тижня" in session.texts[-1]

    await feed_update(
        dispatcher,
        bot,
        callback_update(WeekdayCallback(day=5).pack(), update_id=6).model_dump(mode="json"),
    )
    await feed_update(dispatcher, bot, message_update("10:00", update_id=7).model_dump(mode="json"))
    await feed_update(dispatcher, bot, message_update("20", update_id=8).model_dump(mode="json"))

    report = (await _reports(session_factory))[0]
    assert report.frequency == "weekly"
    assert report.day_of_week == 5


@respx.mock
async def test_monthly_report_validates_the_day(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    _mock_valid_jql(settings)

    await _walk_to_creation(dispatcher, bot, frequency="monthly")
    await feed_update(dispatcher, bot, message_update("31", update_id=6).model_dump(mode="json"))
    assert "від 1 до 28" in session.texts[-1]

    await feed_update(dispatcher, bot, message_update("15", update_id=7).model_dump(mode="json"))
    await feed_update(dispatcher, bot, message_update("08:00", update_id=8).model_dump(mode="json"))
    await feed_update(dispatcher, bot, message_update("10", update_id=9).model_dump(mode="json"))

    report = (await _reports(session_factory))[0]
    assert report.frequency == "monthly"
    assert report.day_of_month == 15


@respx.mock
async def test_invalid_jql_never_becomes_a_report(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(
            200, json={"queries": [{"query": "bad", "errors": ["Field 'nope' does not exist"]}]}
        )
    )

    await feed_update(dispatcher, bot, message_update("/schedule").model_dump(mode="json"))
    await feed_update(
        dispatcher,
        bot,
        callback_update(ScheduleSourceCallback(source="jql").pack(), update_id=2).model_dump(
            mode="json"
        ),
    )
    await feed_update(
        dispatcher, bot, message_update("nope = 1", update_id=3).model_dump(mode="json")
    )

    assert "не приймає цей JQL" in session.texts[-1]
    assert await _reports(session_factory) == []


@respx.mock
async def test_bad_time_and_limit_are_rejected(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    _mock_valid_jql(settings)

    await _walk_to_creation(dispatcher, bot)
    await feed_update(
        dispatcher, bot, message_update("вранці", update_id=6).model_dump(mode="json")
    )
    assert "Не зрозумів час" in session.texts[-1]

    await feed_update(dispatcher, bot, message_update("09:00", update_id=7).model_dump(mode="json"))
    await feed_update(dispatcher, bot, message_update("999", update_id=8).model_dump(mode="json"))
    assert "від 1 до 100" in session.texts[-1]
    assert await _reports(session_factory) == []


# --- listing and actions ---------------------------------------------


async def test_schedules_is_empty_at_first(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    await feed_update(dispatcher, bot, message_update("/schedules").model_dump(mode="json"))
    assert "ще немає звітів" in session.texts[0]


async def _make_report(session_factory: Any, chat_id: int) -> int:
    async with session_scope(session_factory) as session:
        report = await reports_repo.create(
            session,
            chat_id=chat_id,
            name="Дайджест",
            source_type="jql",
            source_value="project = FEST",
            frequency="daily",
            at_time=time(9, 0),
            timezone="Europe/Kyiv",
        )
        return report.id


async def test_schedules_lists_reports_with_actions(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    chat_id = await _connect(session_factory)
    await _make_report(session_factory, chat_id)

    await feed_update(dispatcher, bot, message_update("/schedules").model_dump(mode="json"))

    assert "Дайджест" in session.texts[-1]
    assert "Щоденний о 09:00" in session.texts[-1]
    buttons = [b.text for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
    assert "Надіслати зараз" in buttons


async def test_a_report_can_be_paused_and_resumed(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, _session = bot_env
    chat_id = await _connect(session_factory)
    report_id = await _make_report(session_factory, chat_id)
    data = ReportActionCallback(report_id=report_id, action="toggle").pack()

    await feed_update(dispatcher, bot, callback_update(data).model_dump(mode="json"))
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None and not report.enabled

    await feed_update(dispatcher, bot, callback_update(data, update_id=3).model_dump(mode="json"))
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None and report.enabled


async def test_a_report_can_be_deleted(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    chat_id = await _connect(session_factory)
    report_id = await _make_report(session_factory, chat_id)

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            ReportActionCallback(report_id=report_id, action="delete").pack()
        ).model_dump(mode="json"),
    )

    assert await _reports(session_factory) == []
    assert "видалено" in session.texts[-1]


@respx.mock
async def test_send_now_posts_the_report_without_rescheduling(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    chat_id = await _connect(session_factory)
    report_id = await _make_report(session_factory, chat_id)
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={"issues": [{"key": "FEST-1", "fields": {"summary": "тест"}}], "isLast": True},
        )
    )

    async with session_scope(session_factory) as db:
        report = await reports_repo.get(db, report_id)
        assert report is not None
        before = report.next_run_at

    await feed_update(
        dispatcher,
        bot,
        callback_update(ReportActionCallback(report_id=report_id, action="run").pack()).model_dump(
            mode="json"
        ),
    )

    assert "FEST-1" in session.texts[-1]
    async with session_scope(session_factory) as db:
        report = await reports_repo.get(db, report_id)
        assert report is not None
        assert report.next_run_at == before


async def test_another_chats_report_is_untouchable(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _connect(session_factory)
    async with session_scope(session_factory) as db:
        other = await chats_repo.upsert(db, telegram_chat_id=777, chat_type="private", title=None)
        other_id = other.id
    foreign_id = await _make_report(session_factory, other_id)

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            ReportActionCallback(report_id=foreign_id, action="delete").pack()
        ).model_dump(mode="json"),
    )

    assert len(await _reports(session_factory)) == 1
    assert session.method_names() == ["AnswerCallbackQuery"]


async def test_disconnect_removes_reports(bot_env: Any, session_factory: Any) -> None:
    from app.telegram.keyboards import DisconnectCallback

    dispatcher, bot, _session = bot_env
    chat_id = await _connect(session_factory)
    await _make_report(session_factory, chat_id)

    await feed_update(
        dispatcher,
        bot,
        callback_update(DisconnectCallback(action="confirm", user_id=200).pack()).model_dump(
            mode="json"
        ),
    )

    assert await _reports(session_factory) == []
