"""arq worker entrypoint.

Everything with business meaning runs here: event processing, permission
checks, rendering, delivery, scheduled reports, token and webhook refresh.
"""

from __future__ import annotations

from typing import Any, ClassVar

from arq.connections import RedisSettings

from app.config import Settings, get_settings
from app.db.base import create_engine, create_session_factory
from app.logging_setup import configure_logging, get_logger

log = get_logger(__name__)


async def ping(ctx: dict[str, Any]) -> str:
    """Trivial job used by smoke tests and deploy verification."""
    return "pong"


async def startup(ctx: dict[str, Any]) -> None:
    settings: Settings = get_settings()
    configure_logging(settings)
    if settings.sentry_dsn:
        import sentry_sdk

        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.environment,
            traces_sample_rate=0.0,
            send_default_pii=False,
        )
    engine = create_engine(settings)
    ctx["settings"] = settings
    ctx["engine"] = engine
    ctx["session_factory"] = create_session_factory(engine)
    log.info("worker_started", environment=settings.environment)


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["engine"].dispose()
    log.info("worker_stopped")


class WorkerSettings:
    """arq entrypoint: `arq app.worker.WorkerSettings`."""

    functions: ClassVar[list[Any]] = [ping]
    cron_jobs: ClassVar[list[Any]] = []
    on_startup = startup
    on_shutdown = shutdown
    max_tries = 4
    job_timeout = 120
    keep_result = 3600
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
