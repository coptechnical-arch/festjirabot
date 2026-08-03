"""arq worker entrypoint.

Everything with business meaning runs here: Telegram command handling, OAuth
completion, event processing, permission checks, rendering, delivery,
scheduled reports, token and webhook refresh.
"""

from __future__ import annotations

from typing import Any, ClassVar

from arq.connections import RedisSettings

from app.config import Settings, get_settings
from app.db.base import create_engine, create_session_factory
from app.http import create_http_client
from app.jira.oauth_service import complete_connect
from app.logging_setup import configure_logging, get_logger
from app.telegram.bot import create_bot, create_dispatcher, feed_update

log = get_logger(__name__)


async def ping(ctx: dict[str, Any]) -> str:
    """Trivial job used by smoke tests and deploy verification."""
    return "pong"


async def process_telegram_update(ctx: dict[str, Any], update: dict[str, Any]) -> None:
    """Run one Telegram update through the aiogram dispatcher."""
    await feed_update(ctx["dispatcher"], ctx["bot"], update)


async def complete_oauth(ctx: dict[str, Any], state: str, code: str) -> str:
    """Exchange an authorization code and bind the account to its chat."""
    outcome = await complete_connect(
        state=state,
        code=code,
        settings=ctx["settings"],
        session_factory=ctx["session_factory"],
        http=ctx["http"],
        bot=ctx["bot"],
    )
    return "ok" if outcome.ok else "failed"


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
    session_factory = create_session_factory(engine)
    http = create_http_client(settings)
    bot = create_bot(settings)
    dispatcher = create_dispatcher(
        settings=settings,
        session_factory=session_factory,
        http=http,
        redis=ctx["redis"],
    )

    ctx.update(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        http=http,
        bot=bot,
        dispatcher=dispatcher,
    )

    await bot.set_webhook(
        settings.telegram_webhook_url,
        secret_token=settings.telegram_webhook_secret.get_secret_value(),
        allowed_updates=["message", "edited_message", "callback_query"],
        drop_pending_updates=False,
    )
    log.info("worker_started", environment=settings.environment)


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["bot"].session.close()
    await ctx["http"].aclose()
    await ctx["engine"].dispose()
    log.info("worker_stopped")


class WorkerSettings:
    """arq entrypoint: `arq app.worker.WorkerSettings`."""

    functions: ClassVar[list[Any]] = [ping, process_telegram_update, complete_oauth]
    cron_jobs: ClassVar[list[Any]] = []
    on_startup = startup
    on_shutdown = shutdown
    max_tries = 4
    job_timeout = 120
    keep_result = 3600
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
