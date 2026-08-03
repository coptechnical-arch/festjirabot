"""Jira Cloud REST v3 client.

Base URL is https://api.atlassian.com/ex/jira/{cloudId} — every call is made
with a *user's* token, so Jira itself enforces that user's permissions.

Retry policy (§6.4 of the spec):
  429  -> honour Retry-After
  5xx  -> exponential backoff, at most 4 attempts total
  4xx  -> no retry (401 gets exactly one forced token refresh)
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any, Protocol

import httpx

from app.config import Settings
from app.logging_setup import get_logger

log = get_logger(__name__)

MAX_ATTEMPTS = 4
BACKOFF_BASE_SEC = 0.5
MAX_RETRY_AFTER_SEC = 60.0


class TokenProvider(Protocol):
    """Supplies a valid access token, refreshing it when needed."""

    async def get_token(self, *, force_refresh: bool = False) -> str: ...


class JiraError(Exception):
    """Any non-success response from Jira."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class JiraPermissionError(JiraError):
    """403/404: the token's owner cannot see this resource.

    Jira answers 404 for issues a user may not view, so the two are treated
    identically — the caller must not reveal which one it was.
    """


class JiraRateLimitError(JiraError):
    """429 that survived all retries."""


class JiraClient:
    """Thin wrapper around the REST v3 API for a single Jira identity."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        settings: Settings,
        tokens: TokenProvider,
    ) -> None:
        self._http = http
        self._settings = settings
        self._tokens = tokens
        self._base = settings.jira_api_base

    # --- transport -----------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Perform a request and return the decoded JSON body (None on 204)."""
        response = await self._send(method, path, params=params, json=json)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None,
        json: dict[str, Any] | None,
    ) -> httpx.Response:
        url = f"{self._base}{path}"
        refreshed = False
        last_error: Exception | None = None

        for attempt in range(1, MAX_ATTEMPTS + 1):
            token = await self._tokens.get_token()
            try:
                response = await self._http.request(
                    method,
                    url,
                    params=params,
                    json=json,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                )
            except httpx.HTTPError as exc:
                last_error = exc
                log.warning(
                    "jira_request_failed",
                    jira_endpoint=path,
                    attempt=attempt,
                    error=type(exc).__name__,
                )
                if attempt == MAX_ATTEMPTS:
                    raise JiraError(f"transport error: {type(exc).__name__}") from exc
                await asyncio.sleep(BACKOFF_BASE_SEC * 2.0 ** (attempt - 1))
                continue

            log.info(
                "jira_request",
                jira_endpoint=path,
                method=method,
                status=response.status_code,
                attempt=attempt,
            )

            if response.status_code < 400:
                return response

            if response.status_code == 401 and not refreshed:
                # Token died mid-flight (revoked or rotated elsewhere).
                refreshed = True
                await self._tokens.get_token(force_refresh=True)
                continue

            if response.status_code in (403, 404):
                raise JiraPermissionError(f"no access to {path}", status=response.status_code)

            if response.status_code == 429:
                delay = _retry_after_seconds(response, attempt)
                if attempt == MAX_ATTEMPTS:
                    raise JiraRateLimitError("rate limited by Jira", status=429)
                log.warning("jira_rate_limited", jira_endpoint=path, delay=delay)
                await asyncio.sleep(delay)
                continue

            if response.status_code >= 500:
                if attempt == MAX_ATTEMPTS:
                    raise JiraError(
                        f"server error {response.status_code}", status=response.status_code
                    )
                await asyncio.sleep(BACKOFF_BASE_SEC * 2.0 ** (attempt - 1))
                continue

            raise JiraError(
                f"unexpected status {response.status_code} for {path}",
                status=response.status_code,
            )

        raise JiraError(f"exhausted retries for {path}") from last_error

    # --- endpoints -----------------------------------------------------

    async def get_myself(self) -> dict[str, Any]:
        """GET /rest/api/3/myself — the profile behind the current token."""
        result: dict[str, Any] = await self.request("GET", "/rest/api/3/myself")
        return result

    async def get_issue(
        self, issue_key: str, *, fields: str | None = None, expand: str | None = None
    ) -> dict[str, Any]:
        """GET /rest/api/3/issue/{issueIdOrKey}.

        Raises JiraPermissionError when the user may not see the issue — this
        is the permission gate used before every delivery.
        """
        params: dict[str, Any] = {}
        if fields:
            params["fields"] = fields
        if expand:
            params["expand"] = expand
        result: dict[str, Any] = await self.request(
            "GET", f"/rest/api/3/issue/{issue_key}", params=params or None
        )
        return result


def _retry_after_seconds(response: httpx.Response, attempt: int) -> float:
    raw = response.headers.get("Retry-After")
    if raw:
        with suppress(ValueError):
            return min(float(raw), MAX_RETRY_AFTER_SEC)
    return min(BACKOFF_BASE_SEC * 2.0**attempt, MAX_RETRY_AFTER_SEC)
