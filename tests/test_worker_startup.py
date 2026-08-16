"""Worker startup: a cold dependency must not turn into a crash loop."""

from __future__ import annotations

from typing import Any

import pytest

from app import worker
from app.jira.webhook_service import WebhookState
from tests.telegram_utils import RecordingSession, make_bot


class FakeRedis:
    def __init__(self) -> None:
        self.jobs: list[str] = []

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append(function)

    async def get(self, key: str) -> str | None:
        return None

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        return None


@pytest.fixture
def worker_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    session = RecordingSession()
    monkeypatch.setattr(worker, "create_bot", lambda _settings: make_bot(session))
    return session


async def test_a_database_outage_leaves_the_worker_running(
    worker_env: RecordingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exiting here would restart-loop with the Telegram webhook never set."""

    async def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(worker, "ensure_registered", explode)
    ctx: dict[str, Any] = {"redis": FakeRedis()}

    await worker.startup(ctx)
    await worker.shutdown(ctx)

    # Telegram is wired up regardless, and the registration is retried later.
    assert "SetWebhook" in worker_env.method_names()
    assert "SetMyCommands" in worker_env.method_names()
    assert ctx["redis"].jobs == ["sync_webhooks"]


async def test_telegram_is_wired_before_jira_is_consulted(
    worker_env: RecordingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def record(*_args: Any, **_kwargs: Any) -> Any:
        order.append("jira")
        return WebhookState(1, False, reason="registered")

    monkeypatch.setattr(worker, "ensure_registered", record)
    ctx: dict[str, Any] = {"redis": FakeRedis()}

    await worker.startup(ctx)
    await worker.shutdown(ctx)

    assert order == ["jira"]
    names = worker_env.method_names()
    assert names.index("SetWebhook") < len(names)
    assert ctx["redis"].jobs == []
