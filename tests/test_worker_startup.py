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


# --- an update that cannot reach the database -------------------------


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
        self.sent.append((chat_id, text))


def _update(chat_id: int = 100, message_thread_id: int | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"message_id": 5, "chat": {"id": chat_id}, "text": "/status"}
    if message_thread_id is not None:
        message["message_thread_id"] = message_thread_id
        message["is_topic_message"] = True
    return {"update_id": 1, "message": message}


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ({"message": {"chat": {"id": 42}}}, 42),
        ({"edited_message": {"chat": {"id": 43}}}, 43),
        ({"callback_query": {"message": {"chat": {"id": 44}}}}, 44),
        ({"callback_query": {"id": "no message"}}, None),
        ({}, None),
    ],
)
def test_where_to_answer_is_found_in_any_update_shape(
    update: dict[str, Any], expected: int | None
) -> None:
    assert worker.chat_id_of(update) == expected


async def test_the_last_failed_attempt_tells_the_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries are invisible; silence looks like a broken bot."""

    async def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(worker, "feed_update", unreachable)
    sender = FakeSender()
    ctx: dict[str, Any] = {
        "dispatcher": None,
        "bot": None,
        "sender": sender,
        "job_try": 4,
        "max_tries": 4,
    }

    with pytest.raises(TimeoutError):
        await worker.process_telegram_update(ctx, _update())

    assert sender.sent == [(100, worker.t("service_unavailable"))]


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ({"message": {"message_thread_id": 7, "is_topic_message": True}}, 7),
        # A reply in an ordinary supergroup carries a thread id and is not a topic.
        ({"message": {"message_thread_id": 7}}, 0),
        ({"callback_query": {"message": {"message_thread_id": 8, "is_topic_message": True}}}, 8),
        ({"message": {"chat": {"id": 1}}}, 0),
        ({}, 0),
    ],
)
def test_the_topic_to_answer_in_is_found_in_any_update_shape(
    update: dict[str, Any], expected: int
) -> None:
    assert worker.thread_id_of(update) == expected


async def test_the_apology_goes_back_into_the_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answering the group instead would put it where nobody is looking."""

    async def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError

    threads: list[int | None] = []

    class ThreadAwareSender:
        async def send_message(
            self, chat_id: int, text: str, *, message_thread_id: int | None = None, **_: Any
        ) -> None:
            threads.append(message_thread_id)

    monkeypatch.setattr(worker, "feed_update", unreachable)
    ctx: dict[str, Any] = {
        "dispatcher": None,
        "bot": None,
        "sender": ThreadAwareSender(),
        "job_try": 4,
        "max_tries": 4,
    }

    with pytest.raises(TimeoutError):
        await worker.process_telegram_update(ctx, _update(message_thread_id=17))

    assert threads == [17]


async def test_earlier_attempts_stay_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry may still succeed, so there is nothing to apologise for yet."""

    async def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(worker, "feed_update", unreachable)
    sender = FakeSender()
    ctx: dict[str, Any] = {
        "dispatcher": None,
        "bot": None,
        "sender": sender,
        "job_try": 1,
        "max_tries": 4,
    }

    with pytest.raises(TimeoutError):
        await worker.process_telegram_update(ctx, _update())

    assert sender.sent == []


async def test_a_bug_in_a_handler_is_not_reported_as_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("handler bug")

    monkeypatch.setattr(worker, "feed_update", broken)
    sender = FakeSender()
    ctx: dict[str, Any] = {"dispatcher": None, "bot": None, "sender": sender, "job_try": 4}

    with pytest.raises(ValueError, match="handler bug"):
        await worker.process_telegram_update(ctx, _update())

    assert sender.sent == []
