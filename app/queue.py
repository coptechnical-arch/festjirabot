"""Job names and enqueue helpers.

The API process only ever enqueues; every job body lives in the worker.
"""

from __future__ import annotations

from typing import Any, Protocol

from arq import ArqRedis

from app.logging_setup import get_logger

log = get_logger(__name__)

JOB_TELEGRAM_UPDATE = "process_telegram_update"
JOB_COMPLETE_OAUTH = "complete_oauth"
JOB_PROCESS_EVENT = "process_event"
JOB_SEND_REPORT = "send_report"
JOB_SYNC_WEBHOOKS = "sync_webhooks"


async def enqueue_telegram_update(redis: ArqRedis, update: dict[str, Any]) -> None:
    """Hand a raw Telegram update to the worker.

    `_job_id` deduplicates Telegram's own retries of the same update_id.
    """
    update_id = update.get("update_id")
    await redis.enqueue_job(
        JOB_TELEGRAM_UPDATE,
        update,
        _job_id=f"tg:{update_id}" if update_id is not None else None,
    )


async def enqueue_complete_oauth(redis: ArqRedis, *, state: str, code: str) -> None:
    await redis.enqueue_job(JOB_COMPLETE_OAUTH, state, code, _job_id=f"oauth:{state}")


async def enqueue_process_event(redis: ArqRedis, event_id: int) -> None:
    """Hand a stored Jira event to the worker.

    The job id makes a re-enqueue of the same event a no-op while the first
    attempt is still queued or running.
    """
    await redis.enqueue_job(JOB_PROCESS_EVENT, event_id, _job_id=f"event:{event_id}")


async def enqueue_report(redis: ArqRedis, report_id: int) -> None:
    """Dispatch one scheduled report.

    The job id keeps a slow run from being started twice by the next tick.
    """
    await redis.enqueue_job(JOB_SEND_REPORT, report_id, _job_id=f"report:{report_id}")


class JobEnqueuer(Protocol):
    """arq's Redis, narrowed to what handlers need to schedule work."""

    async def enqueue_job(self, function: str, *args: object, **kwargs: object) -> object: ...


async def enqueue_webhook_sync(redis: JobEnqueuer) -> None:
    """Re-register instance webhooks after the subscription set changed.

    Debounced by job id: a burst of /watch commands collapses into one sync.
    """
    await redis.enqueue_job(JOB_SYNC_WEBHOOKS, _job_id="webhooks:sync", _defer_by=5)
