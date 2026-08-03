"""Search, count, JQL validation and filter endpoints."""

from __future__ import annotations

import json

import httpx
import respx

from app.config import Settings
from app.jira.client import JiraClient
from tests.test_jira_client import FakeTokens


def _client(settings: Settings, http: httpx.AsyncClient) -> JiraClient:
    return JiraClient(http, settings, FakeTokens())


@respx.mock
async def test_search_uses_the_current_endpoint_and_token_paging(settings: Settings) -> None:
    route = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {"key": "PROJ-1", "fields": {"summary": "перша"}},
                    {"key": "PROJ-2", "fields": {"summary": "друга"}},
                ],
                "nextPageToken": "tok-2",
                "isLast": False,
            },
        )
    )
    async with httpx.AsyncClient() as http:
        page = await _client(settings, http).search_issues("project = PROJ", max_results=2)

    assert [issue.key for issue in page.issues] == ["PROJ-1", "PROJ-2"]
    assert page.has_more
    body = json.loads(route.calls[0].request.content)
    assert body["jql"] == "project = PROJ"
    assert body["maxResults"] == 2
    # The new endpoint returns id+key only unless fields are requested.
    assert "summary" in body["fields"]
    assert "nextPageToken" not in body


@respx.mock
async def test_next_page_token_is_forwarded(settings: Settings) -> None:
    route = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [], "isLast": True})
    )
    async with httpx.AsyncClient() as http:
        page = await _client(settings, http).search_issues("project = PROJ", next_page_token="tok")

    assert json.loads(route.calls[0].request.content)["nextPageToken"] == "tok"
    assert not page.has_more


@respx.mock
async def test_last_page_is_not_offered_for_paging(settings: Settings) -> None:
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [], "nextPageToken": "x", "isLast": True})
    )
    async with httpx.AsyncClient() as http:
        page = await _client(settings, http).search_issues("project = PROJ")
    assert not page.has_more


@respx.mock
async def test_approximate_count(settings: Settings) -> None:
    route = respx.post(f"{settings.jira_api_base}/rest/api/3/search/approximate-count").mock(
        return_value=httpx.Response(200, json={"count": 17})
    )
    async with httpx.AsyncClient() as http:
        count = await _client(settings, http).approximate_count("project = PROJ")

    assert count == 17
    assert json.loads(route.calls[0].request.content) == {"jql": "project = PROJ"}


@respx.mock
async def test_valid_jql_reports_no_errors(settings: Settings) -> None:
    route = respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(200, json={"queries": [{"query": "project = PROJ"}]})
    )
    async with httpx.AsyncClient() as http:
        errors = await _client(settings, http).validate_jql("project = PROJ")

    assert errors == []
    assert route.calls[0].request.url.params["validation"] == "strict"


@respx.mock
async def test_invalid_jql_returns_jira_messages(settings: Settings) -> None:
    respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(
            200,
            json={
                "queries": [
                    {
                        "query": "project = ",
                        "errors": ["Error in the JQL Query: Expecting a value"],
                    }
                ]
            },
        )
    )
    async with httpx.AsyncClient() as http:
        errors = await _client(settings, http).validate_jql("project = ")

    assert errors == ["Error in the JQL Query: Expecting a value"]


@respx.mock
async def test_filter_search_is_paginated_and_expanded(settings: Settings) -> None:
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/filter/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [
                    {"id": "10001", "name": "Мої баги", "jql": "type = Bug", "favourite": True}
                ],
                "startAt": 0,
                "maxResults": 10,
                "total": 1,
                "isLast": True,
            },
        )
    )
    async with httpx.AsyncClient() as http:
        page = await _client(settings, http).search_filters(max_results=10)

    assert page.values[0].name == "Мої баги"
    assert page.values[0].favourite
    assert page.is_last
    params = route.calls[0].request.url.params
    assert params["maxResults"] == "10"
    assert "jql" in params["expand"]


@respx.mock
async def test_get_filter_returns_its_jql(settings: Settings) -> None:
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(
            200, json={"id": "10001", "name": "Мої баги", "jql": "type = Bug"}
        )
    )
    async with httpx.AsyncClient() as http:
        saved = await _client(settings, http).get_filter("10001")
    assert saved.jql == "type = Bug"


@respx.mock
async def test_unknown_response_fields_are_ignored(settings: Settings) -> None:
    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {
                        "key": "PROJ-1",
                        "brandNewField": {"x": 1},
                        "fields": {"summary": "ok", "somethingElse": 42},
                    }
                ],
                "isLast": True,
                "warnings": ["ignore me"],
            },
        )
    )
    async with httpx.AsyncClient() as http:
        page = await _client(settings, http).search_issues("project = PROJ")
    assert page.issues[0].summary == "ok"


@respx.mock
async def test_project_listing_follows_pagination(settings: Settings) -> None:
    """Jira caps a page at 50; the webhook fallback needs the whole list."""
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/project/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "values": [{"key": f"P{index:02d}"} for index in range(50)],
                    "isLast": False,
                },
            ),
            httpx.Response(200, json={"values": [{"key": "TAIL"}], "isLast": True}),
        ]
    )
    async with httpx.AsyncClient() as http:
        keys = await _client(settings, http).list_project_keys(limit=100)

    assert len(keys) == 51
    assert keys[-1] == "TAIL"
    assert route.calls[1].request.url.params["startAt"] == "50"


@respx.mock
async def test_project_listing_stops_at_the_limit(settings: Settings) -> None:
    respx.get(f"{settings.jira_api_base}/rest/api/3/project/search").mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"key": f"P{index:02d}"} for index in range(50)], "isLast": False},
        )
    )
    async with httpx.AsyncClient() as http:
        keys = await _client(settings, http).list_project_keys(limit=60)
    assert len(keys) == 60
