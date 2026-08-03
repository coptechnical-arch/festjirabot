"""API surface: it must validate, enqueue and return — nothing else."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db.base import session_scope
from app.db.models import EventInbox
from app.db.repositories import oauth_states as states_repo
from app.main import create_app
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
async def test_redelivered_webhook_is_not_queued_twice(
    settings: Settings, session_factory: Any
) -> None:
    app, redis = _app(settings, session_factory)
    async with _client(app) as client:
        first = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())
        second = await client.post("/webhooks/jira/jira-secret", json=_jira_payload())

    assert first.status_code == second.status_code == 200
    assert second.json()["duplicate"] is True
    assert len(redis.jobs) == 1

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
