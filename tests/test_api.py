"""API surface: it must validate, enqueue and return — nothing else."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db.base import session_scope
from app.db.models import EventInbox
from app.db.repositories import oauth_states as states_repo
from app.main import create_app
from app.pipeline.inbox import parse_event, store_event
from tests.conftest import requires_db


class FakeArqRedis:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((name, args, kwargs))

    async def ping(self) -> bool:
        return True


def _app(settings: Settings, session_factory: Any = None) -> tuple[Any, FakeArqRedis]:
    app = create_app(settings)
    redis = FakeArqRedis()
    app.state.redis = redis
    app.state.session_factory = session_factory or _null_session_factory()
    return app, redis


def _null_session_factory() -> Any:
    @asynccontextmanager
    async def cm() -> Any:
        raise AssertionError("the database must not be touched on this path")
        yield  # pragma: no cover

    class _Factory:
        def __call__(self) -> Any:
            return cm()

    return _Factory()


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


# --- Telegram webhook ------------------------------------------------


async def test_telegram_webhook_requires_the_secret_header(settings: Settings) -> None:
    app, redis = _app(settings)
    async with _client(app) as client:
        response = await client.post("/telegram/webhook", json={"update_id": 1})
    assert response.status_code == 403
    assert redis.jobs == []


async def test_telegram_webhook_rejects_a_wrong_secret(settings: Settings) -> None:
    app, redis = _app(settings)
    async with _client(app) as client:
        response = await client.post(
            "/telegram/webhook",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "not-it"},
        )
    assert response.status_code == 403
    assert redis.jobs == []


async def test_telegram_webhook_enqueues_and_deduplicates(settings: Settings) -> None:
    app, redis = _app(settings)
    update = {"update_id": 42, "message": {"text": "/start"}}
    async with _client(app) as client:
        response = await client.post(
            "/telegram/webhook",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret"},
        )

    assert response.status_code == 200
    name, args, kwargs = redis.jobs[0]
    assert name == "process_telegram_update"
    assert args[0] == update
    # Telegram resends the same update_id; the job id makes that harmless.
    assert kwargs["_job_id"] == "tg:42"


# --- OAuth callback --------------------------------------------------


async def test_callback_without_code_shows_an_error_page(settings: Settings) -> None:
    app, redis = _app(settings)
    async with _client(app) as client:
        response = await client.get("/oauth/callback", params={"error": "access_denied"})
    assert response.status_code == 400
    assert "Не вдалося" in response.text
    assert redis.jobs == []


@requires_db
async def test_callback_with_a_valid_state_queues_the_exchange(
    settings: Settings, session_factory: Any
) -> None:
    async with session_scope(session_factory) as session:
        await states_repo.create(
            session, state="s-1", telegram_chat_id=1, telegram_user_id=2, ttl_sec=600
        )

    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        response = await client.get("/oauth/callback", params={"code": "c", "state": "s-1"})

    assert response.status_code == 200
    assert "Готово" in response.text
    name, args, kwargs = redis.jobs[0]
    assert name == "complete_oauth"
    assert args == ("s-1", "c")
    assert kwargs["_job_id"] == "oauth:s-1"

    # The state survives until the worker consumes it.
    async with session_scope(session_factory) as session:
        assert await states_repo.peek(session, "s-1") is not None


@requires_db
async def test_callback_with_an_unknown_state_is_not_queued(
    settings: Settings, session_factory: Any
) -> None:
    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        response = await client.get("/oauth/callback", params={"code": "c", "state": "nope"})
    assert response.status_code == 400
    assert redis.jobs == []


# --- Jira webhook ----------------------------------------------------


def _jira_payload(changelog_id: str = "9001") -> dict[str, Any]:
    return {
        "webhookEvent": "jira:issue_updated",
        "timestamp": 1_700_000_000_000,
        "issue": {"id": "10001", "key": "PROJ-1"},
        "user": {"accountId": "acc-1"},
        "changelog": {"id": changelog_id, "items": [{"field": "status", "fieldId": "status"}]},
    }


async def test_jira_webhook_rejects_a_wrong_secret(settings: Settings) -> None:
    app, redis = _app(settings)
    async with _client(app) as client:
        response = await client.post("/webhooks/jira/not-the-secret", json=_jira_payload())
    assert response.status_code == 403
    assert redis.jobs == []


@requires_db
async def test_jira_webhook_stores_and_enqueues(settings: Settings, session_factory: Any) -> None:
    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        response = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())

    assert response.status_code == 200
    name, args, kwargs = redis.jobs[0]
    assert name == "process_event"
    assert kwargs["_job_id"] == f"event:{args[0]}"

    async with session_scope(session_factory) as session:
        stored = (await session.execute(select(EventInbox))).scalars().all()
    assert len(stored) == 1
    assert stored[0].issue_key == "PROJ-1"
    assert stored[0].status == "pending"


@requires_db
async def test_a_redelivery_is_stored_once_and_targets_the_same_job(
    settings: Settings, session_factory: Any
) -> None:
    """Jira resends freely; the job id is what keeps processing single."""
    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        first = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())
        second = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())

    assert first.status_code == second.status_code == 200
    assert second.json()["requeued"] is True
    # Same job id both times, so arq runs it once whatever Jira does.
    assert {job[2]["_job_id"] for job in redis.jobs} == {"event:1"}

    async with session_scope(session_factory) as session:
        stored = (await session.execute(select(EventInbox))).scalars().all()
    assert len(stored) == 1


@requires_db
async def test_distinct_changes_are_separate_events(
    settings: Settings, session_factory: Any
) -> None:
    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        await client.post("/webhooks/jira/jira-secret", json=_jira_payload("9001"))
        await client.post("/webhooks/jira/jira-secret", json=_jira_payload("9002"))
    assert len(redis.jobs) == 2


async def test_non_object_payload_is_rejected(settings: Settings) -> None:
    app, _redis = _app(settings)
    async with _client(app) as client:
        response = await client.post("/webhooks/jira/jira-secret", json=["nope"])
    assert response.status_code == 400


# --- a queue that is not up yet ---------------------------------------


async def test_connect_queue_returns_none_instead_of_raising(
    settings: Settings, monkeypatch: Any
) -> None:
    """The API must bind its port even when Redis is still waking up."""
    from app import queue as queue_module

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("refused")

    monkeypatch.setattr(queue_module, "create_pool", refuse)
    assert await queue_module.connect_queue(settings) is None


async def test_connect_queue_gives_up_on_a_hanging_redis(
    settings: Settings, monkeypatch: Any
) -> None:
    from app import queue as queue_module

    async def hang(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(10)

    monkeypatch.setattr(queue_module, "create_pool", hang)
    monkeypatch.setattr(queue_module, "CONNECT_TIMEOUT_SEC", 0.05)
    assert await queue_module.connect_queue(settings) is None


@requires_db
async def test_a_jira_event_that_cannot_be_queued_is_not_acknowledged(
    settings: Settings, session_factory: Any, monkeypatch: Any
) -> None:
    """A 2xx would tell Jira it was delivered and the event would be lost."""
    from app.api import deps

    async def no_queue(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(deps, "connect_queue", no_queue)

    app = create_app(settings)
    app.state.redis = None
    app.state.session_factory = session_factory

    async with _client(app) as client:
        response = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())

    assert response.status_code == 503
    async with session_scope(session_factory) as session:
        stored = (await session.execute(select(EventInbox))).scalars().all()
    assert len(stored) == 1
    assert stored[0].status == "pending"


@requires_db
async def test_jiras_retry_queues_an_event_the_first_attempt_never_did(
    settings: Settings, session_factory: Any
) -> None:
    """Deduplication must not swallow the retry that fixes a lost event."""
    async with session_scope(session_factory) as session:
        payload = _jira_payload()
        await store_event(session, payload, parse_event(payload))

    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        response = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())

    assert response.status_code == 200
    assert response.json() == {"ok": True, "requeued": True}
    assert [job[0] for job in redis.jobs] == ["process_event"]


@requires_db
async def test_a_redelivery_of_a_finished_event_is_only_acknowledged(
    settings: Settings, session_factory: Any
) -> None:
    async with session_scope(session_factory) as session:
        payload = _jira_payload()
        event_id = await store_event(session, payload, parse_event(payload))
        assert event_id is not None
        event = await session.get(EventInbox, event_id)
        assert event is not None
        event.status = "done"

    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        response = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())

    assert response.json() == {"ok": True, "duplicate": True}
    assert redis.jobs == []


async def test_a_telegram_update_that_cannot_be_queued_is_not_acknowledged(
    settings: Settings, monkeypatch: Any
) -> None:
    from app.api import deps

    async def no_queue(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(deps, "connect_queue", no_queue)

    app = create_app(settings)
    app.state.redis = None
    app.state.session_factory = _null_session_factory()

    async with _client(app) as client:
        response = await client.post(
            "/telegram/webhook",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret"},
        )

    assert response.status_code == 503


async def test_the_queue_is_picked_up_after_a_late_reconnect(
    settings: Settings, monkeypatch: Any
) -> None:
    """Startup may have run before Redis was ready."""
    from app.api import deps

    late = FakeArqRedis()

    async def connect(*_args: Any, **_kwargs: Any) -> Any:
        return late

    monkeypatch.setattr(deps, "connect_queue", connect)

    app = create_app(settings)
    app.state.redis = None
    app.state.session_factory = _null_session_factory()

    async with _client(app) as client:
        response = await client.post(
            "/telegram/webhook",
            json={"update_id": 7},
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret"},
        )

    assert response.status_code == 200
    assert [job[0] for job in late.jobs] == ["process_telegram_update"]
    # And it is remembered rather than reconnected on every request.
    assert app.state.redis is late
