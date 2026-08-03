"""Running scheduled reports against a real database."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Any

import httpx
import respx

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import reports as reports_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.reports.runner import due_report_ids, run_report
from app.telegram.sender import SendResult, SendStatus
from tests.conftest import requires_db

pytestmark = requires_db

TG_CHAT_ID = -3003


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **_: Any) -> SendResult:
        self.sent.append((chat_id, text))
        return SendResult(SendStatus.SENT, message_id=1)


async def make_report(
    session_factory: Any,
    *,
    connected: bool = True,
    source_type: str = "jql",
    source_value: str = "project = PROJ",
    frequency: str = "daily",
    at_time: time = time(9, 0),
    max_issues: int = 20,
    notify_when_empty: bool = True,
) -> int:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=TG_CHAT_ID, chat_type="supergroup", title="Команда"
        )
        if connected:
            account = await accounts_repo.upsert(
                session,
                profile=AtlassianProfile("acc-1", "Іван", None, None),
                tokens=TokenSet(
                    access_token="at",
                    refresh_token="rt",
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    scopes=("read:jira-work",),
                ),
                cloud_id="cloud-id-123",
            )
            await chats_repo.bind_account(
                session, chat, jira_account_id=account.id, connected_by_tg_user_id=5
            )
        report = await reports_repo.create(
            session,
            chat_id=chat.id,
            name="Ранковий дайджест",
            source_type=source_type,
            source_value=source_value,
            frequency=frequency,
            at_time=at_time,
            timezone="Europe/Kyiv",
            max_issues=max_issues,
            notify_when_empty=notify_when_empty,
        )
        return report.id


def mock_search(settings: Settings, *, issues: int = 2) -> Any:
    payload = {
        "issues": [
            {
                "key": f"PROJ-{index}",
                "fields": {
                    "summary": f"задача {index}",
                    "status": {
                        "name": "To Do" if index % 2 else "In Progress",
                        "statusCategory": {"key": "new" if index % 2 else "indeterminate"},
                    },
                    "assignee": {"accountId": "u", "displayName": "Іван Петренко"},
                },
            }
            for index in range(1, issues + 1)
        ],
        "isLast": True,
    }
    return respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json=payload)
    )


async def run(session_factory: Any, settings: Settings, report_id: int, **kwargs: Any) -> Any:
    sender = FakeSender()
    async with httpx.AsyncClient() as http:
        result = await run_report(
            report_id,
            settings=settings,
            session_factory=session_factory,
            http=http,
            sender=sender,  # type: ignore[arg-type]
            **kwargs,
        )
    return result, sender


# --- happy path ------------------------------------------------------


@respx.mock
async def test_report_is_grouped_by_status(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory)
    mock_search(settings, issues=3)

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "sent"
    text = sender.sent[0][1]
    assert "<b>Ранковий дайджест</b>" in text
    assert "щоденний" in text
    assert "<b>To Do (2)</b>" in text
    assert "<b>In Progress (1)</b>" in text
    assert "Усього: 3" in text


@respx.mock
async def test_max_issues_is_passed_to_jira(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory, max_issues=5)
    route = mock_search(settings, issues=1)

    await run(session_factory, settings, report_id)

    import json as _json

    assert _json.loads(route.calls[0].request.content)["maxResults"] == 5


@respx.mock
async def test_a_saved_filter_contributes_its_jql(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory, source_type="filter", source_value="10001")
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(200, json={"id": "10001", "name": "Баги", "jql": "type = Bug"})
    )
    route = mock_search(settings, issues=1)

    result, _sender = await run(session_factory, settings, report_id)

    import json as _json

    assert result.status == "sent"
    assert _json.loads(route.calls[0].request.content)["jql"] == "type = Bug"


@respx.mock
async def test_running_advances_the_schedule(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory)
    mock_search(settings, issues=1)

    # Pretend the moment has arrived, as the cron tick would.
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        report.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
        overdue = report.next_run_at

    await run(session_factory, settings, report_id)

    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        assert report.next_run_at > overdue
        assert report.next_run_at > datetime.now(UTC)
        assert report.last_run_at is not None


@respx.mock
async def test_send_now_does_not_move_the_schedule(
    session_factory: Any, settings: Settings
) -> None:
    report_id = await make_report(session_factory)
    mock_search(settings, issues=1)

    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        before = report.next_run_at

    result, sender = await run(session_factory, settings, report_id, reschedule=False)

    assert result.status == "sent"
    assert sender.sent
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        assert report.next_run_at == before


# --- empty results ---------------------------------------------------


@respx.mock
async def test_empty_report_still_reports_by_default(
    session_factory: Any, settings: Settings
) -> None:
    report_id = await make_report(session_factory)
    mock_search(settings, issues=0)

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "empty"
    assert "задач немає" in sender.sent[0][1]


@respx.mock
async def test_empty_report_can_stay_silent(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory, notify_when_empty=False)
    mock_search(settings, issues=0)

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "empty"
    assert sender.sent == []


# --- failures --------------------------------------------------------


@respx.mock
async def test_a_broken_query_notifies_the_chat(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory)
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(400, json={"errorMessages": ["bad jql"]})
    )

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "failed"
    assert "не виконався" in sender.sent[0][1]


@respx.mock
async def test_three_failures_disable_the_report(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory)
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(400, json={"errorMessages": ["bad jql"]})
    )

    for _ in range(2):
        result, _sender = await run(session_factory, settings, report_id)
        assert result.status == "failed"

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "disabled"
    assert "вимкнено" in sender.sent[0][1]
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        assert not report.enabled


@respx.mock
async def test_a_successful_run_clears_the_failure_streak(
    session_factory: Any, settings: Settings
) -> None:
    report_id = await make_report(session_factory)
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(400, json={"errorMessages": ["bad jql"]})
    )
    await run(session_factory, settings, report_id)

    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [], "isLast": True})
    )
    await run(session_factory, settings, report_id)

    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        assert report.consecutive_failures == 0


@respx.mock
async def test_a_disconnected_chat_is_told_to_reconnect(
    session_factory: Any, settings: Settings
) -> None:
    report_id = await make_report(session_factory, connected=False)

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "failed"
    assert "не підключений" in sender.sent[0][1]


@respx.mock
async def test_a_revoked_grant_is_reported(session_factory: Any, settings: Settings) -> None:
    report_id = await make_report(session_factory)
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        account = await accounts_repo.get_by_atlassian_id(session, "acc-1")
        assert account is not None
        account.access_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    respx.post("https://auth.atlassian.com/oauth/token").mock(
        return_value=httpx.Response(403, json={"error": "invalid_grant"})
    )

    result, sender = await run(session_factory, settings, report_id)

    assert result.status == "failed"
    assert "/connect" in sender.sent[0][1]


async def test_a_missing_report_is_a_no_op(session_factory: Any, settings: Settings) -> None:
    result, sender = await run(session_factory, settings, 999_999)
    assert result.status == "skipped"
    assert sender.sent == []


# --- scheduling loop --------------------------------------------------


async def test_only_due_reports_are_dispatched(session_factory: Any) -> None:
    report_id = await make_report(session_factory)

    assert await due_report_ids(session_factory) == []

    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        report.next_run_at = datetime.now(UTC) - timedelta(minutes=1)

    assert await due_report_ids(session_factory) == [report_id]


async def test_disabled_reports_are_never_due(session_factory: Any) -> None:
    report_id = await make_report(session_factory)
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        report.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
        await reports_repo.set_enabled(session, report, False)

    assert await due_report_ids(session_factory) == []


async def test_re_enabling_recomputes_the_next_run(session_factory: Any) -> None:
    report_id = await make_report(session_factory)
    async with session_scope(session_factory) as session:
        report = await reports_repo.get(session, report_id)
        assert report is not None
        await reports_repo.set_enabled(session, report, False)
        report.next_run_at = datetime.now(UTC) - timedelta(days=3)
        report.consecutive_failures = 2

        await reports_repo.set_enabled(session, report, True)
        assert report.next_run_at > datetime.now(UTC)
        assert report.consecutive_failures == 0
