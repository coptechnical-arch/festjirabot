"""M4 acceptance: field presets, quiet hours and batching end to end."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import respx
from sqlalchemy import select

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Chat, Delivery
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import subscriptions as subs_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.pipeline.delivery import deliver_later, flush_batch, process_event
from app.pipeline.inbox import parse_event, store_event
from app.telegram.sender import SendResult, SendStatus
from tests.conftest import requires_db

pytestmark = requires_db

TG_CHAT_ID = -2002
SUBSCRIBER_ACCOUNT = "acc-subscriber"


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **_: Any) -> SendResult:
        self.sent.append((chat_id, text))
        return SendResult(SendStatus.SENT, message_id=900 + len(self.sent))


class FakeQueue:
    """Records deferred jobs instead of scheduling them."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.lists: dict[str, list[str]] = {}
        self.ttls: dict[str, int] = {}
        self.store: dict[str, str] = {}

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((function, args, kwargs))

    # --- redis surface used by the pipeline ---
    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def rpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        return self.lists.get(key, [])

    async def delete(self, key: str) -> int:
        return int(self.lists.pop(key, None) is not None)


def payload(
    *, changes: list[tuple[str, str | None, str | None]], changelog_id: str = "1"
) -> dict[str, Any]:
    return {
        "webhookEvent": "jira:issue_updated",
        "timestamp": 1_700_000_000_000 + int(changelog_id),
        "issue": {"id": "10001", "key": "PROJ-1"},
        "user": {"accountId": "acc-actor", "displayName": "Марія"},
        "changelog": {
            "id": changelog_id,
            "items": [
                {"field": name, "fieldId": name.lower(), "fromString": before, "toString": after}
                for name, before, after in changes
            ],
        },
    }


async def setup_chat(
    session_factory: Any,
    *,
    field_allowlist: list[str] | None = None,
    batch_window_sec: int = 0,
    quiet: tuple[int, int] | None = None,
    timezone: str = "Europe/Kyiv",
) -> tuple[int, int]:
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
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=("read:jira-work",),
            ),
            cloud_id="cloud-id-123",
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=5
        )
        if quiet is not None:
            await chats_repo.set_quiet_hours(session, chat, quiet[0], quiet[1])
        await chats_repo.set_timezone(session, chat, timezone)
        subscription = await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="PROJ",
            events=["issue_updated"],
            field_allowlist=field_allowlist,
            batch_window_sec=batch_window_sec,
        )
        return chat.id, subscription.id


async def store(session_factory: Any, body: dict[str, Any]) -> int:
    async with session_scope(session_factory) as session:
        event_id = await store_event(session, body, parse_event(body))
    assert event_id is not None
    return event_id


def mock_issue(settings: Settings) -> Any:
    return respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "10001",
                "key": "PROJ-1",
                "fields": {
                    "summary": "Не працює логін",
                    "status": {"name": "Done", "statusCategory": {"key": "done"}},
                },
            },
        )
    )


async def run(
    session_factory: Any,
    settings: Settings,
    event_id: int,
    sender: FakeSender,
    queue: FakeQueue,
) -> Any:
    async with httpx.AsyncClient() as http:
        return await process_event(
            event_id,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )


async def deliveries(session_factory: Any) -> list[Delivery]:
    async with session_scope(session_factory) as session:
        return list((await session.execute(select(Delivery))).scalars().all())


# --- field presets ---------------------------------------------------


@respx.mock
async def test_important_preset_ignores_a_description_edit(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, field_allowlist=list(subs_repo.IMPORTANT_FIELDS))
    mock_issue(settings)
    event_id = await store(session_factory, payload(changes=[("description", "a", "b")]))

    sender, queue = FakeSender(), FakeQueue()
    result = await run(session_factory, settings, event_id, sender, queue)

    assert sender.sent == []
    assert result.sent == 0
    assert await deliveries(session_factory) == []


@respx.mock
async def test_important_preset_still_reports_a_status_change(
    session_factory: Any, settings: Settings
) -> None:
    await setup_chat(session_factory, field_allowlist=list(subs_repo.IMPORTANT_FIELDS))
    mock_issue(settings)
    event_id = await store(session_factory, payload(changes=[("status", "To Do", "Done")]))

    sender, queue = FakeSender(), FakeQueue()
    result = await run(session_factory, settings, event_id, sender, queue)

    assert result.sent == 1
    assert "Статус" in sender.sent[0][1]


# --- quiet hours -----------------------------------------------------


@respx.mock
async def test_quiet_hours_postpone_instead_of_dropping(
    session_factory: Any, settings: Settings
) -> None:
    # A window covering every hour of the day is always active.
    await setup_chat(session_factory, quiet=(0, 23), timezone="UTC")
    mock_issue(settings)
    event_id = await store(session_factory, payload(changes=[("status", "To Do", "Done")]))

    sender, queue = FakeSender(), FakeQueue()
    result = await run(session_factory, settings, event_id, sender, queue)

    assert sender.sent == []
    assert result.deferred == 1
    job, args, kwargs = queue.jobs[0]
    assert job == "deliver_later"
    assert kwargs["_defer_by"] > 0
    # The claim is already made, so the resumed job must not duplicate it.
    rows = await deliveries(session_factory)
    assert len(rows) == 1
    assert rows[0].status == "pending"

    async with httpx.AsyncClient() as http:
        outcome = await deliver_later(
            *args,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )

    assert outcome == "sent"
    assert len(sender.sent) == 1
    rows = await deliveries(session_factory)
    assert len(rows) == 1
    assert rows[0].status == "sent"


@respx.mock
async def test_outside_the_quiet_window_delivery_is_immediate(
    session_factory: Any, settings: Settings
) -> None:
    chat_id, _ = await setup_chat(session_factory, quiet=(3, 4), timezone="UTC")
    async with session_scope(session_factory) as session:
        chat = await session.get(Chat, chat_id)
        assert chat is not None
        # Pick a window that cannot contain "now" in UTC.
        hour = datetime.now(UTC).hour
        await chats_repo.set_quiet_hours(session, chat, (hour + 2) % 24, (hour + 3) % 24)

    mock_issue(settings)
    event_id = await store(session_factory, payload(changes=[("status", "To Do", "Done")]))

    sender, queue = FakeSender(), FakeQueue()
    result = await run(session_factory, settings, event_id, sender, queue)

    assert result.sent == 1
    assert queue.jobs == []


# --- batching --------------------------------------------------------


@respx.mock
async def test_five_changes_arrive_as_one_message(session_factory: Any, settings: Settings) -> None:
    chat_id, subscription_id = await setup_chat(session_factory, batch_window_sec=300)
    mock_issue(settings)

    sender, queue = FakeSender(), FakeQueue()
    statuses = ["In Progress", "In Review", "Blocked", "In Review", "Done"]
    previous = "To Do"
    for index, status in enumerate(statuses, start=1):
        event_id = await store(
            session_factory,
            payload(changes=[("status", previous, status)], changelog_id=str(index)),
        )
        await run(session_factory, settings, event_id, sender, queue)
        previous = status

    # Nothing sent yet; one flush job scheduled for the whole window.
    assert sender.sent == []
    flush_jobs = [job for job in queue.jobs if job[0] == "flush_batch"]
    assert len(flush_jobs) == 1
    assert flush_jobs[0][2]["_defer_by"] == 300

    rows = await deliveries(session_factory)
    assert len(rows) == 5
    assert {row.status for row in rows} == {"pending"}

    async with httpx.AsyncClient() as http:
        outcome = await flush_batch(
            chat_id,
            subscription_id,
            "PROJ-1",
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )

    assert outcome == "sent"
    assert len(sender.sent) == 1
    text = sender.sent[0][1]
    # The merge shows where the issue started and where it ended up.
    assert "To Do → <b>Done</b>" in text
    assert "змін: 5" in text

    rows = await deliveries(session_factory)
    assert {row.status for row in rows} == {"sent"}
    assert {row.telegram_message_id for row in rows} == {901}


@respx.mock
async def test_flushing_an_empty_window_is_harmless(
    session_factory: Any, settings: Settings
) -> None:
    chat_id, subscription_id = await setup_chat(session_factory, batch_window_sec=300)
    sender, queue = FakeSender(), FakeQueue()

    async with httpx.AsyncClient() as http:
        outcome = await flush_batch(
            chat_id,
            subscription_id,
            "PROJ-1",
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )

    assert outcome == "empty"
    assert sender.sent == []


@respx.mock
async def test_batching_respects_permissions_at_flush_time(
    session_factory: Any, settings: Settings
) -> None:
    chat_id, subscription_id = await setup_chat(session_factory, batch_window_sec=300)
    respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-1").mock(
        return_value=httpx.Response(403)
    )

    sender, queue = FakeSender(), FakeQueue()
    event_id = await store(session_factory, payload(changes=[("status", "To Do", "Done")]))
    await run(session_factory, settings, event_id, sender, queue)

    async with httpx.AsyncClient() as http:
        outcome = await flush_batch(
            chat_id,
            subscription_id,
            "PROJ-1",
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )

    assert outcome == "skipped_permission"
    assert sender.sent == []
    assert (await deliveries(session_factory))[0].status == "skipped_permission"


@respx.mock
async def test_without_a_queue_batching_is_bypassed(
    session_factory: Any, settings: Settings
) -> None:
    """A worker without a job queue still delivers, just without batching."""
    await setup_chat(session_factory, batch_window_sec=300)
    mock_issue(settings)
    event_id = await store(session_factory, payload(changes=[("status", "To Do", "Done")]))

    sender, queue = FakeSender(), FakeQueue()
    async with httpx.AsyncClient() as http:
        result = await process_event(
            event_id,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
        )

    assert result.sent == 1
    assert len(sender.sent) == 1


@respx.mock
async def test_quiet_hours_and_batching_together_still_deliver(
    session_factory: Any, settings: Settings
) -> None:
    """The two postponements compose: quiet hours defer, batching then merges.

    The resumed job has to carry the event id into the batch buffer — without
    it the flush finds no event and the message disappears without a trace.
    """
    chat_id, subscription_id = await setup_chat(
        session_factory, quiet=(0, 23), timezone="UTC", batch_window_sec=300
    )
    mock_issue(settings)
    event_id = await store(session_factory, payload(changes=[("status", "To Do", "Done")]))

    sender, queue = FakeSender(), FakeQueue()
    result = await run(session_factory, settings, event_id, sender, queue)
    assert result.deferred == 1

    _job, args, _kwargs = queue.jobs[0]
    async with httpx.AsyncClient() as http:
        outcome = await deliver_later(
            *args,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )
    assert outcome == "batched"
    assert sender.sent == []

    async with httpx.AsyncClient() as http:
        flushed = await flush_batch(
            chat_id,
            subscription_id,
            "PROJ-1",
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=queue,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            queue=queue,
        )

    assert flushed == "sent"
    assert len(sender.sent) == 1
    assert "To Do → <b>Done</b>" in sender.sent[0][1]
    rows = await deliveries(session_factory)
    assert [row.status for row in rows] == ["sent"]
