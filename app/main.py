"""FastAPI entrypoint.

This process only accepts and validates inbound HTTP (Jira webhooks, Telegram
updates, OAuth callbacks), enqueues work and returns fast. All business logic
lives in the arq worker — Jira retries slow webhook deliveries, which would
produce duplicates.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health, jira_webhook, oauth_callback, telegram_webhook
from app.config import Settings, get_settings
from app.db.base import create_engine, create_session_factory
from app.logging_setup import configure_logging, get_logger
from app.queue import connect_queue

log = get_logger(__name__)


def _init_sentry(settings: Settings) -> None:
    if not settings.sentry_dsn:
        return
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.environment,
        traces_sample_rate=0.0,
        send_default_pii=False,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    engine = create_engine(settings)
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    # A queue that is not up yet must not stop uvicorn from listening; the
    # endpoints reconnect on demand and answer 503 until it is back.
    app.state.redis = await connect_queue(settings)
    log.info("api_started", environment=settings.environment, queue=app.state.redis is not None)
    try:
        yield
    finally:
        if app.state.redis is not None:
            await app.state.redis.aclose()
        await engine.dispose()
        log.info("api_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    _init_sentry(settings)

    app = FastAPI(
        title="Jira Telegram Bot",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.include_router(health.router)
    app.include_router(oauth_callback.router)
    app.include_router(telegram_webhook.router)
    app.include_router(jira_webhook.router)
    return app


app = create_app()
