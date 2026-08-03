"""Retry, refresh and permission behaviour of the Jira REST client."""

from __future__ import annotations

import httpx
import pytest
import respx

from app.config import Settings
from app.jira.client import (
    JiraClient,
    JiraError,
    JiraPermissionError,
    JiraRateLimitError,
)


class FakeTokens:
    """Records how often a forced refresh was requested."""

    def __init__(self) -> None:
        self.issued: list[str] = []
        self.forced = 0

    async def get_token(self, *, force_refresh: bool = False) -> str:
        if force_refresh:
            self.forced += 1
        token = f"token-{self.forced}"
        self.issued.append(token)
        return token


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries are exercised without actually waiting."""

    async def instant(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.jira.client.asyncio.sleep", instant)


def _client(settings: Settings, tokens: FakeTokens, http: httpx.AsyncClient) -> JiraClient:
    return JiraClient(http, settings, tokens)


@respx.mock
async def test_get_myself_uses_bearer_token(settings: Settings) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1", "displayName": "Іван"})
    )
    tokens = FakeTokens()
    async with httpx.AsyncClient() as http:
        profile = await _client(settings, tokens, http).get_myself()

    assert profile["accountId"] == "acc-1"
    assert route.calls[0].request.headers["Authorization"] == "Bearer token-0"


@respx.mock
async def test_403_becomes_permission_error(settings: Settings) -> None:
    respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-1").mock(
        return_value=httpx.Response(403, json={"errorMessages": ["nope"]})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(JiraPermissionError) as exc:
            await _client(settings, FakeTokens(), http).get_issue("PROJ-1")
    assert exc.value.status == 403


@respx.mock
async def test_404_is_indistinguishable_from_403(settings: Settings) -> None:
    respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-2").mock(
        return_value=httpx.Response(404)
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(JiraPermissionError):
            await _client(settings, FakeTokens(), http).get_issue("PROJ-2")


@respx.mock
async def test_401_triggers_one_forced_refresh_then_succeeds(settings: Settings) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        side_effect=[
            httpx.Response(401),
            httpx.Response(200, json={"accountId": "acc-1"}),
        ]
    )
    tokens = FakeTokens()
    async with httpx.AsyncClient() as http:
        await _client(settings, tokens, http).get_myself()

    assert tokens.forced == 1
    assert route.call_count == 2
    assert route.calls[1].request.headers["Authorization"] == "Bearer token-1"


@respx.mock
async def test_401_twice_is_not_retried_forever(settings: Settings) -> None:
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(return_value=httpx.Response(401))
    async with httpx.AsyncClient() as http:
        with pytest.raises(JiraError):
            await _client(settings, FakeTokens(), http).get_myself()


@respx.mock
async def test_429_honours_retry_after(settings: Settings, no_sleep: None) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"accountId": "acc-1"}),
        ]
    )
    async with httpx.AsyncClient() as http:
        await _client(settings, FakeTokens(), http).get_myself()
    assert route.call_count == 2


@respx.mock
async def test_persistent_429_raises_rate_limit_error(settings: Settings, no_sleep: None) -> None:
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(return_value=httpx.Response(429))
    async with httpx.AsyncClient() as http:
        with pytest.raises(JiraRateLimitError):
            await _client(settings, FakeTokens(), http).get_myself()


@respx.mock
async def test_5xx_is_retried_with_backoff(settings: Settings, no_sleep: None) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(500),
            httpx.Response(200, json={"accountId": "acc-1"}),
        ]
    )
    async with httpx.AsyncClient() as http:
        await _client(settings, FakeTokens(), http).get_myself()
    assert route.call_count == 3


@respx.mock
async def test_400_is_not_retried(settings: Settings, no_sleep: None) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(400, json={"errorMessages": ["bad jql"]})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(JiraError) as exc:
            await _client(settings, FakeTokens(), http).get_myself()
    assert route.call_count == 1
    assert exc.value.status == 400


@respx.mock
async def test_transport_errors_are_retried_then_surface(
    settings: Settings, no_sleep: None
) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        side_effect=httpx.ConnectTimeout("timeout")
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(JiraError):
            await _client(settings, FakeTokens(), http).get_myself()
    assert route.call_count == 4
