"""End-to-end: webhook payload -> deliveries row -> Telegram message."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Chat, Delivery, EventInbox, Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import subscriptions as subs_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.pipeline.delivery import process_event
from app.pipeline.inbox import parse_event, store_event
from app.telegram.sender import SendResult, SendStatus
from tests.conftest import requires_db

pytestmark = requires_db

TG_CHAT_ID = -1001
SUBSCRIBER_ACCOUNT = "acc-subscriber"
ACTOR_ACCOUNT = "acc-actor"


class FakeSender:
    """Captures what would have been sent; scripted to simulate failures."""

    def __init__(self, outcome: SendResult | None = None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.outcome = outcome or SendResult(SendStatus.SENT, message_id=777)

    async def send_message(self, chat_id: int, text: str, **_: Any) -> SendResult:
        self.sent.append((chat_id, text))
        return self.outcome


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


def issue_updated_payload(
    *, key: str = "PROJ-1", actor: str = ACTOR_ACCOUNT, changelog_id: str = "9001"
) -> dict[str, Any]:
    return {
        "webhookEvent": "jira:issue_updated",
        "timestamp": 1_700_000_000_000,
        "issue": {"id": "10001", "key": key},
        "user": {"accountId": actor, "displayName": "Марія Коваленко"},
        "changelog": {
            "id": changelog_id,
            "items": [
                {
                    "field": "status",
                    "fieldId": "status",
                    "fromString": "To Do",
                    "toString": "In Progress",
                }
            ],
        },
    }


async def setup_chat(
    session_factory: Any,
    *,
    target_type: str = "project",
    target_value: str = "PROJ",
    events: list[str] | None = None,
    expires_in_sec: int = 3600,
) -> tuple[int, int]:
    """Connected chat with one subscription. Returns (chat id, subscription id)."""
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=TG_CHAT_ID, chat_type="supergroup", title="Команда"
        )
        account = await accounts_repo.upsert(
            session,
            profile=AtlassianProfile(SUBSCRIBER_ACCOUNT, "Іван", None, None),
            tokens=TokenSet(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(UTC) + timedelta(seconds=expires_in_sec),
                scopes=("read:jira-work",),
            ),
            cloud_id="cloud-id-123",
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=5
        )
        subscription = await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type=target_type,
            target_value=target_value,
            events=events or ["issue_updated", "comment", "issue_created"],
        )
        return chat.id, subscription.id


async def store(session_factory: Any, payload: dict[str, Any]) -> int | None:
    async with session_scope(session_factory) as session:
        return await store_event(session, payload, parse_event(payload))


async def run(session_factory: Any, settings: Settings, event_id: int, sender: FakeSender) -> Any:
    async with httpx.AsyncClient() as http:
        return await process_event(
            event_id,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=FakeRedis(),  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
        )


def mock_issue(settings: Settings, key: str = "PROJ-1", status: int = 200) -> Any:
    body = {
        "id": "10001",
        "key": key,
        "fields": {
            "summary": "Не працює логін",
            "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
            "assignee": {"accountId": "acc-1", "displayName": "Іван Петренко"},
        },
    }
    return respx.get(f"{settings.jira_api_base}/rest/api/3/issue/{key}").mock(
        return_value=httpx.Response(status, json=body if status == 200 else {})
    )


async def deliveries(session_factory: Any) -> list[Delivery]:
    async with session_scope(session_factory) as session:
        result = await session.execute(select(Delivery))
        return list(result.scalars().all())


# --- happy path ------------------------------------------------------


@respx.mock
async def test_status_change_reaches_the_subscribed_chat(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory)
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.sent == 1
    chat_id, text = sender.sent[0]
    assert chat_id == TG_CHAT_ID
    assert "PROJ-1" in text
    assert "Статус: To Do → <b>In Progress</b>" in text
    assert "Марія Коваленко" in text

    rows = await deliveries(session_factory)
    assert [row.status for row in rows] == ["sent"]
    assert rows[0].telegram_message_id == 777

    async with session_scope(session_factory) as session:
        event = await session.get(EventInbox, event_id)
        assert event is not None
        assert event.status == "done"
        assert event.processed_at is not None


@respx.mock
async def test_card_is_built_from_a_fresh_read_not_the_payload(
    session_factory: Any, settings: Settings
) -> None:
    """The webhook body is only a routing hint; content comes from Jira."""
    await setup_chat(session_factory)
    route = mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert route.called
    assert route.calls[0].request.headers["Authorization"] == "Bearer at"
    assert "Не працює логін" in sender.sent[0][1]


# --- deduplication and idempotency -----------------------------------


async def test_duplicate_webhook_is_stored_once(session_factory: Any) -> None:
    payload = issue_updated_payload()
    first = await store(session_factory, payload)
    second = await store(session_factory, payload)
    assert first is not None
    assert second is None


@respx.mock
async def test_reprocessing_an_event_does_not_send_twice(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory)
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    # Simulate a retried job: the event is put back into processing state.
    async with session_scope(session_factory) as session:
        event = await session.get(EventInbox, event_id)
        assert event is not None
        event.status = "processing"

    await run(session_factory, settings, event_id, sender)

    assert len(sender.sent) == 1
    assert len(await deliveries(session_factory)) == 1


@respx.mock
async def test_two_subscriptions_in_one_chat_each_get_their_row(
    session_factory: Any, settings: Settings
) -> None:
    chat_id, _ = await setup_chat(session_factory)
    async with session_scope(session_factory) as session:
        await subs_repo.upsert(
            session,
            chat_id=chat_id,
            target_type="issue",
            target_value="PROJ-1",
            events=["issue_updated"],
        )
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.sent == 2
    assert len(await deliveries(session_factory)) == 2


# --- permissions -----------------------------------------------------


@respx.mock
async def test_no_access_means_no_message(session_factory: Any, settings: Settings) -> None:
    await setup_chat(session_factory)
    mock_issue(settings, status=403)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert result.sent == 0
    rows = await deliveries(session_factory)
    assert [row.status for row in rows] == ["skipped_permission"]


@respx.mock
async def test_404_is_treated_like_403(session_factory: Any, settings: Settings) -> None:
    await setup_chat(session_factory)
    mock_issue(settings, status=404)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert (await deliveries(session_factory))[0].status == "skipped_permission"


# --- filtering -------------------------------------------------------


@respx.mock
async def test_unrelated_project_is_not_delivered(session_factory: Any, settings: Settings) -> None:
    await setup_chat(session_factory, target_value="OTHER")
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert result.sent == 0
    assert await deliveries(session_factory) == []


@respx.mock
async def test_own_change_is_not_echoed_back(session_factory: Any, settings: Settings) -> None:
    await setup_chat(session_factory)
    event_id = await store(session_factory, issue_updated_payload(actor=SUBSCRIBER_ACCOUNT))
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert await deliveries(session_factory) == []


# --- token lifecycle -------------------------------------------------


@respx.mock
async def test_expired_token_is_refreshed_mid_processing(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, expires_in_sec=10)
    respx.post("https://auth.atlassian.com/oauth/token").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "at-new",
                "refresh_token": "rt-new",
                "expires_in": 3600,
                "scope": "read:jira-work",
            },
        )
    )
    route = mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.sent == 1
    assert route.calls[0].request.headers["Authorization"] == "Bearer at-new"


@respx.mock
async def test_revoked_grant_reports_to_the_chat(session_factory: Any, settings: Settings) -> None:
    await setup_chat(session_factory, expires_in_sec=10)
    respx.post("https://auth.atlassian.com/oauth/token").mock(
        return_value=httpx.Response(403, json={"error": "invalid_grant"})
    )
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.failed == 1
    assert "connect" in sender.sent[0][1].lower()
    assert (await deliveries(session_factory))[0].status == "failed"


# --- blocked chats ---------------------------------------------------


@respx.mock
async def test_blocked_chat_is_disabled(session_factory: Any, settings: Settings) -> None:
    chat_id, _ = await setup_chat(session_factory)
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender(SendResult(SendStatus.BLOCKED, error="bot was blocked"))
    await run(session_factory, settings, event_id, sender)

    async with session_scope(session_factory) as session:
        chat = await session.get(Chat, chat_id)
        assert chat is not None
        assert chat.is_blocked
        subscriptions = (
            (await session.execute(select(Subscription).where(Subscription.chat_id == chat_id)))
            .scalars()
            .all()
        )
        assert all(not subscription.enabled for subscription in subscriptions)
    assert (await deliveries(session_factory))[0].status == "failed"


# --- comments and creation -------------------------------------------


@respx.mock
async def test_comment_body_is_fetched_with_the_subscriber_token(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory)
    mock_issue(settings)
    comment_route = respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-1/comment/555").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "555",
                "author": {"accountId": ACTOR_ACCOUNT, "displayName": "Марія Коваленко"},
                "body": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "гляньте, будь ласка"}],
                        }
                    ],
                },
            },
        )
    )
    payload = {
        "webhookEvent": "comment_created",
        "timestamp": 1_700_000_000_000,
        "issue": {"id": "10001", "key": "PROJ-1"},
        "comment": {"id": "555", "author": {"accountId": ACTOR_ACCOUNT}},
    }
    event_id = await store(session_factory, payload)
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert comment_route.called
    text = sender.sent[0][1]
    assert "прокоментував" in text
    assert "гляньте, будь ласка" in text


@respx.mock
async def test_restricted_comment_is_not_leaked(session_factory: Any, settings: Settings) -> None:
    """Comment-level visibility is enforced by Jira on the comment read."""
    await setup_chat(session_factory)
    mock_issue(settings)
    respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-1/comment/555").mock(
        return_value=httpx.Response(404)
    )
    payload = {
        "webhookEvent": "comment_created",
        "timestamp": 1,
        "issue": {"id": "10001", "key": "PROJ-1"},
        "comment": {"id": "555", "author": {"accountId": ACTOR_ACCOUNT}},
    }
    event_id = await store(session_factory, payload)
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert (await deliveries(session_factory))[0].status == "skipped_permission"


@respx.mock
async def test_deleted_issue_probes_project_access(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, events=["issue_deleted"])
    project_route = respx.get(f"{settings.jira_api_base}/rest/api/3/project/PROJ").mock(
        return_value=httpx.Response(200, json={"key": "PROJ", "name": "Fest"})
    )
    payload = {
        "webhookEvent": "jira:issue_deleted",
        "timestamp": 1,
        "issue": {"id": "10001", "key": "PROJ-1"},
        "user": {"accountId": ACTOR_ACCOUNT, "displayName": "Марія"},
    }
    event_id = await store(session_factory, payload)
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert project_route.called
    assert "видалив(ла) задачу" in sender.sent[0][1]


@respx.mock
async def test_deleted_issue_in_an_invisible_project_is_skipped(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, events=["issue_deleted"])
    respx.get(f"{settings.jira_api_base}/rest/api/3/project/PROJ").mock(
        return_value=httpx.Response(403)
    )
    payload = {
        "webhookEvent": "jira:issue_deleted",
        "timestamp": 1,
        "issue": {"id": "10001", "key": "PROJ-1"},
        "user": {"accountId": ACTOR_ACCOUNT},
    }
    event_id = await store(session_factory, payload)
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert (await deliveries(session_factory))[0].status == "skipped_permission"


# --- JQL subscriptions ------------------------------------------------


@respx.mock
async def test_jql_subscription_delivers_when_jira_says_it_matches(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, target_type="jql", target_value="assignee = currentUser()")
    search = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [{"key": "PROJ-1"}], "isLast": True})
    )
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.sent == 1
    import json as _json

    probe = _json.loads(search.calls[0].request.content)["jql"]
    assert "assignee = currentUser()" in probe
    assert "key = PROJ-1" in probe


@respx.mock
async def test_jql_subscription_stays_quiet_when_it_does_not_match(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, target_type="jql", target_value="labels = urgent")
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [], "isLast": True})
    )
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert await deliveries(session_factory) == []


# --- misc ------------------------------------------------------------


async def test_missing_event_is_reported_not_raised(
    session_factory: Any, settings: Settings
) -> None:
    result = await run(session_factory, settings, 999_999, FakeSender())
    assert result.status == "missing"


@pytest.mark.parametrize("status", ["done", "skipped"])
async def test_finished_events_are_not_reprocessed(
    session_factory: Any, settings: Settings, status: str
) -> None:
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None
    async with session_scope(session_factory) as session:
        event = await session.get(EventInbox, event_id)
        assert event is not None
        event.status = status

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)
    assert result.status == status
    assert sender.sent == []


# --- filter subscriptions ---------------------------------------------


@respx.mock
async def test_filter_subscription_resolves_its_jql_from_jira(
    session_factory: Any, settings: Settings
) -> None:
    """The filter id is stored, so its current JQL decides every event."""
    await setup_chat(session_factory, target_type="filter", target_value="10001")
    filter_route = respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(
            200, json={"id": "10001", "name": "Мої баги", "jql": "type = Bug"}
        )
    )
    search = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [{"key": "PROJ-1"}], "isLast": True})
    )
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.sent == 1
    assert filter_route.called
    import json as _json

    probe = _json.loads(search.calls[0].request.content)["jql"]
    assert "type = Bug" in probe
    assert "key = PROJ-1" in probe


@respx.mock
async def test_filter_subscription_stays_quiet_when_the_issue_is_outside(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, target_type="filter", target_value="10001")
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(
            200, json={"id": "10001", "name": "Мої баги", "jql": "type = Bug"}
        )
    )
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [], "isLast": True})
    )
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert await deliveries(session_factory) == []


@respx.mock
async def test_a_deleted_filter_does_not_deliver(session_factory: Any, settings: Settings) -> None:
    await setup_chat(session_factory, target_type="filter", target_value="10001")
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(404)
    )
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    assert sender.sent == []
    assert await deliveries(session_factory) == []


@respx.mock
async def test_the_jql_probe_asks_jira_for_read_after_write_consistency(
    session_factory: Any, settings: Settings
) -> None:
    """Search is eventually consistent; without this the event is dropped."""
    await setup_chat(session_factory, target_type="jql", target_value="status = Done")
    search = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [{"key": "PROJ-1"}], "isLast": True})
    )
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    await run(session_factory, settings, event_id, sender)

    import json as _json

    body = _json.loads(search.calls[0].request.content)
    assert body["reconcileIssues"] == [10001]


@respx.mock
async def test_two_issues_never_share_a_cached_verdict(
    session_factory: Any, settings: Settings
) -> None:
    """The cache key is a digest of (jql, issue), not a truncated hash."""
    await setup_chat(session_factory, target_type="jql", target_value="status = Done")
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        side_effect=[
            httpx.Response(200, json={"issues": [], "isLast": True}),
            httpx.Response(200, json={"issues": [{"key": "PROJ-2"}], "isLast": True}),
        ]
    )
    respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-2").mock(
        return_value=httpx.Response(
            200, json={"id": "10002", "key": "PROJ-2", "fields": {"summary": "друга"}}
        )
    )

    first = await store(session_factory, issue_updated_payload(key="PROJ-1"))
    second = await store(session_factory, issue_updated_payload(key="PROJ-2", changelog_id="9002"))
    assert first is not None and second is not None

    sender = FakeSender()
    await run(session_factory, settings, first, sender)
    await run(session_factory, settings, second, sender)

    # The first issue did not match, the second did — no cross-contamination.
    assert len(sender.sent) == 1
    assert "PROJ-2" in sender.sent[0][1]


@respx.mock
async def test_a_jql_with_order_by_can_still_be_probed(
    session_factory: Any, settings: Settings
) -> None:
    """ORDER BY may only end a query, so wrapping it verbatim gives a 400."""
    from app.pipeline.delivery import strip_order_by

    assert strip_order_by("project = SF ORDER BY created DESC") == "project = SF"
    assert strip_order_by("project = SF order by created") == "project = SF"
    assert strip_order_by("project = SF") == "project = SF"
    # A field that merely contains the words is left alone.
    assert strip_order_by('summary ~ "order by"') == 'summary ~ "order by"'

    await setup_chat(
        session_factory,
        target_type="jql",
        target_value="project = PROJ ORDER BY created DESC",
    )
    search = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [{"key": "PROJ-1"}], "isLast": True})
    )
    mock_issue(settings)
    event_id = await store(session_factory, issue_updated_payload())
    assert event_id is not None

    sender = FakeSender()
    result = await run(session_factory, settings, event_id, sender)

    assert result.sent == 1
    import json as _json

    probe = _json.loads(search.calls[0].request.content)["jql"]
    assert "ORDER BY" not in probe.upper()
