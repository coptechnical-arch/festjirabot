"""arq worker entrypoint.

Everything with business meaning runs here: Telegram command handling, OAuth
completion, event processing, permission checks, rendering, delivery,
scheduled reports, token and webhook refresh.
"""

from __future__ import annotations

from typing import Any, ClassVar

from arq import cron
from arq.connections import RedisSettings
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings, get_settings
from app.db.base import create_engine, create_session_factory
from app.http import create_http_client
from app.i18n import t
from app.jira.oauth_service import complete_connect
from app.jira.webhook_service import ensure_registered, renew
from app.logging_setup import configure_logging, get_logger
from app.pipeline.delivery import deliver_later as run_deferred
from app.pipeline.delivery import flush_batch as run_flush
from app.pipeline.delivery import process_event as run_event
from app.queue import enqueue_report, enqueue_webhook_sync
from app.reports.runner import due_report_ids as due_reports
from app.reports.runner import run_report as execute_report
from app.telegram.bot import create_bot, create_dispatcher, feed_update, publish_commands
from app.telegram.sender import TelegramSender

log = get_logger(__name__)


async def ping(ctx: dict[str, Any]) -> str:
    """Trivial job used by smoke tests and deploy verification."""
    return "pong"


# Anything that means "a dependency is not reachable" rather than "this code
# is wrong": asyncpg raises a bare TimeoutError, SQLAlchemy wraps the rest.
INFRASTRUCTURE_ERRORS = (SQLAlchemyError, TimeoutError, OSError)


async def process_telegram_update(ctx: dict[str, Any], update: dict[str, Any]) -> None:
    """Run one Telegram update through the aiogram dispatcher.

    When a dependency is down the job is retried, but the person who typed the
    command hears nothing — so the final attempt says so in the chat instead of
    leaving them looking at silence.
    """
    try:
        await feed_update(ctx["dispatcher"], ctx["bot"], update)
    except INFRASTRUCTURE_ERRORS as exc:
        attempt = int(ctx.get("job_try", 1))
        last_attempt = attempt >= int(ctx.get("max_tries", 1))
        chat_id = chat_id_of(update)
        log.warning(
            "update_failed",
            error=type(exc).__name__,
            attempt=attempt,
            chat_id=chat_id,
        )
        if last_attempt and chat_id is not None:
            await ctx["sender"].send_message(
                chat_id,
                t("service_unavailable"),
                # The person is looking at a forum topic, not at the group.
                message_thread_id=thread_id_of(update),
            )
        raise


def chat_id_of(update: dict[str, Any]) -> int | None:
    """Where to answer, for a message or a button press."""
    message = _message_of(update)
    if message is None:
        return None
    chat = message.get("chat")
    if isinstance(chat, dict) and isinstance(chat.get("id"), int):
        return int(chat["id"])
    return None


def thread_id_of(update: dict[str, Any]) -> int:
    """Which forum topic to answer in; 0 for none.

    Read off the raw update because the dispatcher never got far enough to
    parse it. `is_topic_message` is the deciding field: Telegram also fills
    `message_thread_id` for ordinary replies in a supergroup.
    """
    message = _message_of(update)
    if message is None or not message.get("is_topic_message"):
        return 0
    thread = message.get("message_thread_id")
    return int(thread) if isinstance(thread, int) else 0


def _message_of(update: dict[str, Any]) -> dict[str, Any] | None:
    """The message an update is about, whatever shape it arrived in."""
    for key in ("message", "edited_message"):
        source = update.get(key)
        if isinstance(source, dict):
            return source
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        if isinstance(message, dict):
            return message
    return None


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
    if outcome.ok:
        # A fresh account may be the registrar the webhooks were waiting for —
        # after a reconnect the subscriptions are already there.
        await enqueue_webhook_sync(ctx["redis"])
    return "ok" if outcome.ok else "failed"


async def process_event(ctx: dict[str, Any], event_id: int) -> str:
    """Match a stored Jira event against subscriptions and deliver it."""
    result = await run_event(event_id, **_pipeline_kwargs(ctx))
    return (
        f"sent={result.sent} skipped={result.skipped} "
        f"deferred={result.deferred} batched={result.batched} failed={result.failed}"
    )


def _pipeline_kwargs(ctx: dict[str, Any]) -> dict[str, Any]:
    """Shared dependencies for every pipeline entry point."""
    return {
        "settings": ctx["settings"],
        "session_factory": ctx["session_factory"],
        "http": ctx["http"],
        "redis": ctx["redis"],
        "sender": ctx["sender"],
        # arq's Redis doubles as the job queue for deferred work.
        "queue": ctx["redis"],
    }


async def deliver_later(
    ctx: dict[str, Any], event_id: int, subscription_id: int, delivery_id: int
) -> str:
    """Resume a delivery that quiet hours postponed."""
    return await run_deferred(event_id, subscription_id, delivery_id, **_pipeline_kwargs(ctx))


async def flush_batch(
    ctx: dict[str, Any], chat_db_id: int, subscription_id: int, issue_key: str
) -> str:
    """Send the merged card for one batching window."""
    return await run_flush(chat_db_id, subscription_id, issue_key, **_pipeline_kwargs(ctx))


async def tick_reports(ctx: dict[str, Any]) -> str:
    """Once a minute: enqueue every report whose moment has come.

    The tick only dispatches — one slow or broken report cannot delay the
    others or take the loop down.
    """
    report_ids = await due_reports(ctx["session_factory"])
    for report_id in report_ids:
        await enqueue_report(ctx["redis"], report_id)
    return f"due={len(report_ids)}"


async def send_report(ctx: dict[str, Any], report_id: int) -> str:
    """Run one scheduled report."""
    run = await execute_report(
        report_id,
        settings=ctx["settings"],
        session_factory=ctx["session_factory"],
        http=ctx["http"],
        sender=ctx["sender"],
    )
    return run.status


async def sync_webhooks(ctx: dict[str, Any]) -> str:
    """Re-check which projects need webhooks after a subscription changed."""
    state = await ensure_registered(
        ctx["settings"], ctx["session_factory"], ctx["http"], redis=ctx["redis"]
    )
    return state.reason


async def refresh_webhooks(ctx: dict[str, Any]) -> str:
    """Daily: push out the 30-day expiry of the dynamic webhooks.

    Without this the bot goes quiet after a month with nothing in the logs.
    """
    state = await renew(ctx["settings"], ctx["session_factory"], ctx["http"])
    return state.reason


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
        sender=TelegramSender(bot),
    )

    # Telegram first: it is what makes the bot answer at all, and it must not
    # depend on Jira or the database being reachable this second.
    await publish_commands(bot)
    await bot.set_webhook(
        settings.telegram_webhook_url,
        secret_token=settings.telegram_webhook_secret.get_secret_value(),
        allowed_updates=["message", "edited_message", "callback_query"],
        drop_pending_updates=False,
    )

    try:
        state = await ensure_registered(settings, session_factory, http, redis=ctx["redis"])
        log.info("webhook_state", reason=state.reason, registered=state.registered)
    except Exception as exc:
        # Raising here would exit(1), Fly would restart, and the loop would
        # repeat for as long as Postgres is unreachable — with the Telegram
        # webhook never set. Retry as a job instead; the daily cron and
        # /status are the other paths back to a registered state.
        log.error("webhook_registration_deferred", error=f"{type(exc).__name__}: {exc}"[:200])
        await enqueue_webhook_sync(ctx["redis"])

    log.info("worker_started", environment=settings.environment)


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["bot"].session.close()
    await ctx["http"].aclose()
    await ctx["engine"].dispose()
    log.info("worker_stopped")


class WorkerSettings:
    """arq entrypoint: `arq app.worker.WorkerSettings`."""

    functions: ClassVar[list[Any]] = [
        ping,
        process_telegram_update,
        complete_oauth,
        process_event,
        deliver_later,
        flush_batch,
        refresh_webhooks,
        sync_webhooks,
        tick_reports,
        send_report,
    ]
    cron_jobs: ClassVar[list[Any]] = [
        # Dynamic webhooks expire after 30 days; renew daily at 03:17 UTC.
        cron(refresh_webhooks, hour=3, minute=17, run_at_startup=False),
        # Scheduled reports are dispatched on a one-minute tick.
        cron(tick_reports, second=5, run_at_startup=False),
    ]
    on_startup = startup
    on_shutdown = shutdown
    max_tries = 4
    job_timeout = 120
    keep_result = 3600
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
