"""Atlassian OAuth 2.0 (3LO) flow.

Endpoints per https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/

    authorize   GET  https://auth.atlassian.com/authorize
    token       POST https://auth.atlassian.com/oauth/token
    resources   GET  https://api.atlassian.com/oauth/token/accessible-resources

Notes on things Atlassian does *not* provide:

* PKCE is not documented for Cloud 3LO. The bot is a confidential client, so
  CSRF protection rests on the single-use `state` value (10 min TTL).
* There is no token revocation API — Atlassian staff have confirmed apps
  cannot revoke grants. /disconnect therefore deletes local state and points
  the user at https://id.atlassian.com/manage-profile/apps.

Refresh tokens rotate: every successful refresh returns a new refresh token
and invalidates the previous one, so persistence must be atomic.
"""

from __future__ import annotations

import secrets
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import Settings
from app.logging_setup import get_logger

log = get_logger(__name__)

AUTHORIZE_URL = "https://auth.atlassian.com/authorize"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"  # noqa: S105 - endpoint, not a secret
ACCESSIBLE_RESOURCES_URL = "https://api.atlassian.com/oauth/token/accessible-resources"
MANAGE_APPS_URL = "https://id.atlassian.com/manage-profile/apps"

# write:jira-work is deliberately absent: v1 performs no actions on issues.
# manage:jira-webhook is what the dynamic webhook endpoints require — without
# it POST /rest/api/3/webhook answers 401 even though the rest of the API works.
SCOPES = (
    "read:jira-work",
    "read:jira-user",
    "manage:jira-webhook",
    "offline_access",
)

# Refresh this long before the access token actually expires.
REFRESH_MARGIN = timedelta(minutes=5)


class OAuthError(Exception):
    """OAuth exchange failed. `retryable` is False for a rejected grant."""

    def __init__(self, message: str, *, code: str = "", retryable: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class InvalidGrantError(OAuthError):
    """The refresh token was rejected — the user must re-run /connect."""

    def __init__(self, message: str = "invalid_grant") -> None:
        super().__init__(message, code="invalid_grant", retryable=False)


@dataclass(frozen=True, slots=True)
class TokenSet:
    """A freshly issued token pair."""

    access_token: str
    refresh_token: str
    expires_at: datetime
    scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AtlassianProfile:
    """Result of GET /rest/api/3/myself, trimmed to what we store."""

    account_id: str
    display_name: str | None
    email: str | None
    avatar_url: str | None


def generate_state() -> str:
    """Single-use, unguessable CSRF token for the authorize round trip."""
    return secrets.token_urlsafe(32)


def build_authorize_url(settings: Settings, state: str) -> str:
    """Consent URL the user opens in a browser."""
    query = urlencode(
        {
            "audience": "api.atlassian.com",
            "client_id": settings.jira_client_id,
            "scope": " ".join(SCOPES),
            "redirect_uri": settings.oauth_redirect_uri,
            "state": state,
            "response_type": "code",
            "prompt": "consent",
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def _parse_token_response(data: dict[str, Any]) -> TokenSet:
    refresh_token = data.get("refresh_token")
    if not refresh_token:
        # Happens when offline_access was not granted; without it the account
        # would silently stop working in an hour.
        raise OAuthError("no refresh_token in response", code="no_refresh_token", retryable=False)
    expires_in = int(data.get("expires_in", 3600))
    return TokenSet(
        access_token=data["access_token"],
        refresh_token=refresh_token,
        expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
        scopes=tuple(str(data.get("scope", "")).split()) or SCOPES,
    )


async def _post_token(client: httpx.AsyncClient, payload: dict[str, str]) -> TokenSet:
    try:
        response = await client.post(TOKEN_URL, json=payload)
    except httpx.HTTPError as exc:
        raise OAuthError(f"token endpoint unreachable: {type(exc).__name__}") from exc

    if response.status_code in (400, 401, 403):
        body: dict[str, Any] = {}
        with suppress(ValueError):
            body = response.json()
        code = str(body.get("error", "")) or f"http_{response.status_code}"
        log.warning("oauth_token_rejected", grant_type=payload.get("grant_type"), error_code=code)
        if code == "invalid_grant":
            raise InvalidGrantError()
        raise OAuthError(f"token request rejected: {code}", code=code, retryable=False)

    if response.status_code >= 400:
        raise OAuthError(f"token endpoint returned {response.status_code}")

    return _parse_token_response(response.json())


async def exchange_code(client: httpx.AsyncClient, settings: Settings, code: str) -> TokenSet:
    """Swap an authorization code for the initial token pair."""
    return await _post_token(
        client,
        {
            "grant_type": "authorization_code",
            "client_id": settings.jira_client_id,
            "client_secret": settings.jira_client_secret.get_secret_value(),
            "code": code,
            "redirect_uri": settings.oauth_redirect_uri,
        },
    )


async def refresh_tokens(
    client: httpx.AsyncClient, settings: Settings, refresh_token: str
) -> TokenSet:
    """Rotate the token pair. Raises InvalidGrantError if the grant is dead."""
    return await _post_token(
        client,
        {
            "grant_type": "refresh_token",
            "client_id": settings.jira_client_id,
            "client_secret": settings.jira_client_secret.get_secret_value(),
            "refresh_token": refresh_token,
        },
    )


async def fetch_accessible_resources(
    client: httpx.AsyncClient, access_token: str
) -> list[dict[str, Any]]:
    """Sites this grant can reach; used to verify the expected cloudId."""
    response = await client.get(
        ACCESSIBLE_RESOURCES_URL,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    if response.status_code >= 400:
        raise OAuthError(f"accessible-resources returned {response.status_code}")
    resources: list[dict[str, Any]] = response.json()
    return resources


def has_expected_cloud(resources: list[dict[str, Any]], cloud_id: str) -> bool:
    return any(resource.get("id") == cloud_id for resource in resources)


@dataclass(frozen=True, slots=True)
class JiraSite:
    """The Jira site an authorisation grants access to."""

    cloud_id: str
    url: str
    name: str


def choose_site(resources: list[dict[str, Any]], expected_cloud_id: str = "") -> JiraSite | None:
    """Pick the site this grant is for.

    With `JIRA_CLOUD_ID` configured the bot is pinned to that site and anything
    else is refused; without it, the site simply comes from the grant, which is
    what makes the deployment work without knowing cloud ids up front.
    """
    for resource in resources:
        cloud_id = str(resource.get("id") or "")
        if not cloud_id:
            continue
        if expected_cloud_id and cloud_id != expected_cloud_id:
            continue
        return JiraSite(
            cloud_id=cloud_id,
            url=str(resource.get("url") or "").rstrip("/"),
            name=str(resource.get("name") or ""),
        )
    return None


def needs_refresh(expires_at: datetime, *, now: datetime | None = None) -> bool:
    """True once the access token is within REFRESH_MARGIN of expiring."""
    now = now or datetime.now(UTC)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at - REFRESH_MARGIN <= now
