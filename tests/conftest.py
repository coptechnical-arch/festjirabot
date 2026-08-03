"""Shared fixtures. Env is stubbed before any app module is imported."""

from __future__ import annotations

import os
from collections.abc import Iterator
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
