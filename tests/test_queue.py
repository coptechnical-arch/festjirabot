"""Job ids: dedupe the same work, never block the next occurrence."""

from __future__ import annotations

import time
from typing import Any

from app import queue


class FakeArq:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((function, args, kwargs))


async def test_a_burst_of_subscription_changes_collapses_into_one_sync() -> None:
    redis = FakeArq()
    await queue.enqueue_webhook_sync(redis)
    await queue.enqueue_webhook_sync(redis)

    ids = {job[2]["_job_id"] for job in redis.jobs}
    assert len(ids) == 1


async def test_a_later_change_is_not_swallowed_by_the_earlier_one() -> None:
    """arq drops a job whose id still has a stored result — ids must move on."""
    redis = FakeArq()
    await queue.enqueue_webhook_sync(redis)
    first = redis.jobs[0][2]["_job_id"]

    # A minute later the bucket differs, so the job is a new one.
    minute = int(time.time() // 60)
    assert first == f"webhooks:sync:{minute}"
    assert f"webhooks:sync:{minute + 1}" != first


async def test_report_ids_are_unique_per_minute_not_forever() -> None:
    redis = FakeArq()
    await queue.enqueue_report(redis, 7)  # type: ignore[arg-type]

    job_id = redis.jobs[0][2]["_job_id"]
    assert job_id.startswith("report:7:")
    assert job_id != "report:7"


async def test_telegram_updates_dedupe_by_update_id() -> None:
    redis = FakeArq()
    await queue.enqueue_telegram_update(redis, {"update_id": 42})  # type: ignore[arg-type]
    assert redis.jobs[0][2]["_job_id"] == "tg:42"


async def test_an_update_without_an_id_is_still_accepted() -> None:
    redis = FakeArq()
    await queue.enqueue_telegram_update(redis, {})  # type: ignore[arg-type]
    assert redis.jobs[0][2]["_job_id"] is None


async def test_events_dedupe_by_event_id() -> None:
    redis = FakeArq()
    await queue.enqueue_process_event(redis, 5)  # type: ignore[arg-type]
    assert redis.jobs[0][2]["_job_id"] == "event:5"
