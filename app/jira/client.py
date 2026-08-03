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
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, Protocol

import httpx

from app.config import Settings
from app.jira.schemas import (
    DEFAULT_ISSUE_FIELDS,
    Comment,
    FilterPage,
    FilterSummary,
    SearchPage,
)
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
        cloud_id: str | None = None,
    ) -> None:
        self._http = http
        self._settings = settings
        self._tokens = tokens
        # Which Jira site to talk to comes from the account that authorised,
        # not from configuration; the setting is only a fallback pin.
        self._base = settings.jira_api_base_for(cloud_id)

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
                f"unexpected status {response.status_code} for {path}: {_details(response)}",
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

    async def get_comment(self, issue_key: str, comment_id: str) -> Comment:
        """GET /rest/api/3/issue/{issueIdOrKey}/comment/{id}.

        Fetched with the subscriber's token so comment-level visibility
        restrictions are enforced by Jira, not guessed by us.
        """
        payload = await self.request("GET", f"/rest/api/3/issue/{issue_key}/comment/{comment_id}")
        return Comment.model_validate(payload or {})

    async def get_project(self, project_key: str) -> dict[str, Any]:
        """GET /rest/api/3/project/{projectIdOrKey}.

        Used as the permission probe for deleted issues, which can no longer
        be fetched themselves.
        """
        result: dict[str, Any] = await self.request("GET", f"/rest/api/3/project/{project_key}")
        return result

    async def search_issues(
        self,
        jql: str,
        *,
        fields: Sequence[str] = DEFAULT_ISSUE_FIELDS,
        max_results: int = 50,
        next_page_token: str | None = None,
        reconcile_issues: Sequence[int] | None = None,
    ) -> SearchPage:
        """POST /rest/api/3/search/jql.

        Replaces the removed /rest/api/3/search (CHANGE-2046): pagination is
        token-based and the response carries no `total`, hence
        `approximate_count` for counts.

        `reconcile_issues` asks Jira for read-after-write consistency on those
        issue ids. Search is otherwise eventually consistent, so an issue that
        changed a second ago can be missing from the results — which, for a
        webhook-driven bot, means a notification that never arrives.
        """
        body: dict[str, Any] = {
            "jql": jql,
            "fields": list(fields),
            "maxResults": max_results,
        }
        if next_page_token:
            body["nextPageToken"] = next_page_token
        if reconcile_issues:
            body["reconcileIssues"] = [int(value) for value in reconcile_issues][:50]
        payload = await self.request("POST", "/rest/api/3/search/jql", json=body)
        return SearchPage.model_validate(payload or {})

    async def approximate_count(self, jql: str) -> int:
        """POST /rest/api/3/search/approximate-count."""
        payload = await self.request(
            "POST", "/rest/api/3/search/approximate-count", json={"jql": jql}
        )
        return int((payload or {}).get("count", 0))

    async def validate_jql(self, jql: str) -> list[str]:
        """POST /rest/api/3/jql/parse — returns human-readable errors, if any.

        The removed search endpoint had `validateQuery`; the parse endpoint is
        its replacement and does not touch any issues.
        """
        payload = await self.request(
            "POST",
            "/rest/api/3/jql/parse",
            params={"validation": "strict"},
            json={"queries": [jql]},
        )
        queries = (payload or {}).get("queries") or []
        if not queries:
            return ["не вдалося перевірити запит"]
        errors = queries[0].get("errors") or []
        return [str(error) for error in errors]

    async def list_project_keys(self, *, limit: int = 100) -> list[str]:
        """GET /rest/api/3/project/search — projects this token can browse.

        Paginated: Jira caps a page at 50, and the fallback needs the whole
        list, otherwise projects silently fall outside the webhook filters.
        """
        keys: list[str] = []
        start_at = 0
        while len(keys) < limit:
            payload = await self.request(
                "GET",
                "/rest/api/3/project/search",
                params={"maxResults": 50, "startAt": start_at, "orderBy": "key"},
            )
            values = (payload or {}).get("values") or []
            keys.extend(str(item["key"]) for item in values if item.get("key"))
            if (payload or {}).get("isLast", True) or not values:
                break
            start_at += len(values)
        return keys[:limit]

    async def search_filters(
        self, *, start_at: int = 0, max_results: int = 50, account_id: str | None = None
    ) -> FilterPage:
        """GET /rest/api/3/filter/search — the caller's visible filters."""
        params: dict[str, Any] = {
            "startAt": start_at,
            "maxResults": max_results,
            "expand": "jql,owner,viewUrl",
            "orderBy": "name",
        }
        if account_id:
            params["accountId"] = account_id
        payload = await self.request("GET", "/rest/api/3/filter/search", params=params)
        return FilterPage.model_validate(payload or {})

    async def get_filter(self, filter_id: str | int) -> FilterSummary:
        """GET /rest/api/3/filter/{id} — used to resolve a saved filter's JQL."""
        payload = await self.request("GET", f"/rest/api/3/filter/{filter_id}")
        return FilterSummary.model_validate(payload or {})


def _details(response: httpx.Response) -> str:
    """Jira's own explanation, which is what makes a 400 actionable."""
    with suppress(ValueError):
        body = response.json()
        if isinstance(body, dict):
            messages = body.get("errorMessages") or []
            if messages:
                return "; ".join(str(item) for item in messages)[:200]
            errors = body.get("errors")
            if errors:
                return str(errors)[:200]
    return response.text[:200]


def _retry_after_seconds(response: httpx.Response, attempt: int) -> float:
    raw = response.headers.get("Retry-After")
    if raw:
        with suppress(ValueError):
            return min(float(raw), MAX_RETRY_AFTER_SEC)
    return min(BACKOFF_BASE_SEC * 2.0**attempt, MAX_RETRY_AFTER_SEC)
