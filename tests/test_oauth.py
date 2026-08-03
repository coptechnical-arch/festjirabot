"""Unit tests for the OAuth 2.0 (3LO) primitives."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx

from app.config import Settings
from app.jira import oauth


async def test_authorize_url_carries_required_params(settings: Settings) -> None:
    url = oauth.build_authorize_url(settings, "state-123")
    parsed = urlparse(url)
    query = {k: v[0] for k, v in parse_qs(parsed.query).items()}

    assert parsed.hostname == "auth.atlassian.com"
    assert parsed.path == "/authorize"
    assert query["audience"] == "api.atlassian.com"
    assert query["client_id"] == "client-id"
    assert query["response_type"] == "code"
    assert query["prompt"] == "consent"
    assert query["state"] == "state-123"
    assert query["redirect_uri"] == "https://bot.example.test/oauth/callback"
    assert query["scope"].split() == [
        "read:jira-work",
        "read:jira-user",
        # Dynamic webhook registration returns 401 without this one.
        "manage:jira-webhook",
        "offline_access",
    ]
    # v1 performs no writes; asking for write scope would be over-reach.
    assert "write:jira-work" not in query["scope"]


def test_state_is_unguessable_and_unique() -> None:
    states = {oauth.generate_state() for _ in range(100)}
    assert len(states) == 100
    assert all(len(s) >= 32 for s in states)


@respx.mock
async def test_exchange_code_returns_token_set(settings: Settings) -> None:
    route = respx.post(oauth.TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "at-1",
                "refresh_token": "rt-1",
                "expires_in": 3600,
                "scope": "read:jira-work offline_access",
            },
        )
    )
    async with httpx.AsyncClient() as client:
        tokens = await oauth.exchange_code(client, settings, "code-abc")

    assert tokens.access_token == "at-1"
    assert tokens.refresh_token == "rt-1"
    assert tokens.scopes == ("read:jira-work", "offline_access")
    assert tokens.expires_at > datetime.now(UTC)

    body = json.loads(route.calls[0].request.content)
    assert body["grant_type"] == "authorization_code"
    assert body["code"] == "code-abc"
    assert body["redirect_uri"] == settings.oauth_redirect_uri
    assert body["client_secret"] == "client-secret"


@respx.mock
async def test_missing_refresh_token_is_fatal(settings: Settings) -> None:
    respx.post(oauth.TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(oauth.OAuthError) as exc:
            await oauth.exchange_code(client, settings, "code")
    assert exc.value.code == "no_refresh_token"
    assert exc.value.retryable is False


@respx.mock
async def test_invalid_grant_raises_dedicated_error(settings: Settings) -> None:
    respx.post(oauth.TOKEN_URL).mock(
        return_value=httpx.Response(403, json={"error": "invalid_grant"})
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(oauth.InvalidGrantError):
            await oauth.refresh_tokens(client, settings, "dead-token")


@respx.mock
async def test_transport_failure_is_retryable(settings: Settings) -> None:
    respx.post(oauth.TOKEN_URL).mock(side_effect=httpx.ConnectError("boom"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(oauth.OAuthError) as exc:
            await oauth.refresh_tokens(client, settings, "rt")
    assert exc.value.retryable is True


@respx.mock
async def test_accessible_resources_and_cloud_check() -> None:
    respx.get(oauth.ACCESSIBLE_RESOURCES_URL).mock(
        return_value=httpx.Response(200, json=[{"id": "cloud-id-123", "name": "fest"}])
    )
    async with httpx.AsyncClient() as client:
        resources = await oauth.fetch_accessible_resources(client, "at")

    assert oauth.has_expected_cloud(resources, "cloud-id-123")
    assert not oauth.has_expected_cloud(resources, "other-cloud")


def test_needs_refresh_uses_five_minute_margin() -> None:
    now = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)
    assert not oauth.needs_refresh(now + timedelta(minutes=6), now=now)
    assert oauth.needs_refresh(now + timedelta(minutes=4), now=now)
    assert oauth.needs_refresh(now - timedelta(seconds=1), now=now)


def test_needs_refresh_treats_naive_datetimes_as_utc() -> None:
    now = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)
    naive = datetime(2026, 8, 3, 12, 30)
    assert not oauth.needs_refresh(naive, now=now)
