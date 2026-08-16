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


def test_the_engine_sends_no_startup_parameters() -> None:
    """pgbouncer rejects startup parameters it does not recognise.

    In transaction mode an unknown one ("unsupported startup parameter: jit")
    fails the connection outright, so the whole app is down — which is exactly
    what happened when the direct Postgres port closed and everything moved to
    the pooler. Same constraint applies to the migration engine.
    """
    import ast
    from pathlib import Path

    # SQLAlchemy keeps `connect_args` in a closure rather than on the engine,
    # so asserting against a built engine silently passes either way: read the
    # keyword out of the source of both call sites instead.
    for path in ("app/db/base.py", "migrations/env.py"):
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        keys = [
            key.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Dict)
            for key in node.keys
            if isinstance(key, ast.Constant)
        ]
        assert "server_settings" not in keys, path
