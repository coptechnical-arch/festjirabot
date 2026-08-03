from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_derived_urls(settings: Settings) -> None:
    assert settings.jira_api_base == "https://api.atlassian.com/ex/jira/cloud-id-123"
    assert settings.oauth_redirect_uri == "https://bot.example.test/oauth/callback"
    assert settings.jira_webhook_url.endswith("/webhooks/jira/jira-secret")
    assert settings.alembic_url.endswith(":5432/db")


def test_watched_projects_are_normalized(settings: Settings) -> None:
    assert settings.watched_projects == ["PROJ", "OPS"]


def test_trailing_slash_is_stripped(settings: Settings) -> None:
    s = Settings(**{**settings.model_dump(), "public_base_url": "https://x.test/"})
    assert s.public_base_url == "https://x.test"


def test_relative_base_url_rejected(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        Settings(**{**settings.model_dump(), "public_base_url": "bot.example.test"})


def test_invalid_log_level_rejected(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        Settings(**{**settings.model_dump(), "log_level": "LOUD"})


def test_missing_required_field_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_percent_signs_are_escaped_for_alembic() -> None:
    """A percent-encoded password must survive Alembic's configparser."""
    from app.db.base import escape_percent_signs, normalize_dsn

    dsn = "postgresql://user:pa%21%21@host:5432/db"
    escaped = escape_percent_signs(normalize_dsn(dsn))
    assert escaped == "postgresql+asyncpg://user:pa%%21%%21@host:5432/db"

    # configparser turns "%%" back into "%", restoring the original DSN.
    import configparser

    parser = configparser.ConfigParser()
    parser.add_section("alembic")
    parser.set("alembic", "sqlalchemy.url", escaped)
    assert parser.get("alembic", "sqlalchemy.url") == normalize_dsn(dsn)
