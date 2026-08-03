"""Application settings, validated at import time."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration. Fails fast on missing/invalid values."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Telegram ---
    telegram_bot_token: SecretStr
    telegram_webhook_secret: SecretStr
    public_base_url: str

    # --- Atlassian ---
    jira_client_id: str
    jira_client_secret: SecretStr
    # Both optional: the values come from the OAuth grant. Set them to pin the
    # bot to one particular Jira site.
    jira_cloud_id: str = ""
    jira_site_url: str = ""
    jira_webhook_secret: SecretStr
    jira_watched_projects: str = ""
    # Atlassian delivers dynamic webhooks to non-public OAuth apps only when
    # the registering user owns the app; leave empty to use the first
    # connected account and rely on the log warning.
    jira_webhook_owner_account_id: str = ""

    # --- Infrastructure ---
    database_url: str
    database_url_direct: str = ""
    redis_url: str
    encryption_key: SecretStr

    # --- Misc ---
    sentry_dsn: str = ""
    log_level: str = "INFO"
    default_timezone: str = "Europe/Kyiv"
    environment: str = "development"

    # --- Tunables (not part of the documented env contract) ---
    jira_connect_timeout: float = 5.0
    jira_read_timeout: float = 20.0
    oauth_state_ttl_sec: int = 600
    issue_preview_throttle_sec: int = 600
    default_max_issues: int = Field(default=20, ge=1, le=100)

    @field_validator("public_base_url")
    @classmethod
    def _require_absolute_url(cls, v: str) -> str:
        if not v.startswith(("https://", "http://")):
            raise ValueError("must be an absolute http(s) URL")
        return v.rstrip("/")

    @field_validator("jira_site_url")
    @classmethod
    def _optional_absolute_url(cls, v: str) -> str:
        if v and not v.startswith(("https://", "http://")):
            raise ValueError("must be an absolute http(s) URL")
        return v.rstrip("/")

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        level = v.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"invalid log level: {v}")
        return level

    @property
    def watched_projects(self) -> list[str]:
        """Project keys the service registers instance-wide webhooks for."""
        return [p.strip().upper() for p in self.jira_watched_projects.split(",") if p.strip()]

    @property
    def alembic_url(self) -> str:
        """Direct (non-pooler) URL for DDL; falls back to the pooler URL."""
        return self.database_url_direct or self.database_url

    def jira_api_base_for(self, cloud_id: str | None = None) -> str:
        """API base for a cloud id; falls back to the configured pin."""
        return f"https://api.atlassian.com/ex/jira/{cloud_id or self.jira_cloud_id}"

    @property
    def jira_api_base(self) -> str:
        return self.jira_api_base_for()

    @property
    def oauth_redirect_uri(self) -> str:
        return f"{self.public_base_url}/oauth/callback"

    @property
    def jira_webhook_url(self) -> str:
        return f"{self.public_base_url}/webhooks/jira/{self.jira_webhook_secret.get_secret_value()}"

    @property
    def telegram_webhook_url(self) -> str:
        return f"{self.public_base_url}/telegram/webhook"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor. Raises ValidationError if the env is incomplete."""
    return Settings()
