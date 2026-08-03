"""Shared fixtures. Env is stubbed before any app module is imported."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from cryptography.fernet import Fernet

_TEST_ENV = {
    "TELEGRAM_BOT_TOKEN": "123456:test-token",
    "TELEGRAM_WEBHOOK_SECRET": "tg-secret",
    "PUBLIC_BASE_URL": "https://bot.example.test",
    "JIRA_CLIENT_ID": "client-id",
    "JIRA_CLIENT_SECRET": "client-secret",
    "JIRA_CLOUD_ID": "cloud-id-123",
    "JIRA_SITE_URL": "https://fest.atlassian.net",
    "JIRA_WEBHOOK_SECRET": "jira-secret",
    "JIRA_WATCHED_PROJECTS": "PROJ, OPS",
    "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:6543/db",
    "DATABASE_URL_DIRECT": "postgresql+asyncpg://u:p@localhost:5432/db",
    "REDIS_URL": "redis://localhost:6379/0",
    "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "SENTRY_DSN": "",
    "ENVIRONMENT": "development",
}

for _key, _value in _TEST_ENV.items():
    os.environ[_key] = _value

# Integration tests run only when a throwaway Postgres is available.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest.fixture
def settings() -> Any:
    """Settings built from the stubbed env, ignoring any local .env file."""
    from app.config import Settings

    return Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _reset_settings_cache() -> Iterator[None]:
    from app.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def db_engine() -> AsyncIterator[Any]:
    """Engine against the test database with a freshly created schema."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")

    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.db import models  # noqa: F401  (registers tables on Base.metadata)
    from app.db.base import Base, normalize_dsn

    engine = create_async_engine(normalize_dsn(TEST_DATABASE_URL), poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.fixture
async def session_factory(db_engine: Any) -> Any:
    from app.db.base import create_session_factory

    return create_session_factory(db_engine)
