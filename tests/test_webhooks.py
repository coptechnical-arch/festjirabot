"""Dynamic webhook registration and the daily renewal."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from app.config import Settings
from app.db.base import session_scope
from app.db.models import WebhookRegistration
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import subscriptions as subs_repo
from app.jira import webhooks
from app.jira.client import JiraClient
from app.jira.oauth import AtlassianProfile, TokenSet
from app.jira.webhook_service import ensure_registered, renew
from tests.conftest import requires_db
from tests.test_jira_client import FakeTokens

pytestmark = requires_db


def _client(settings: Settings, http: httpx.AsyncClient) -> JiraClient:
    return JiraClient(http, settings, FakeTokens())


async def _connect_owner(session_factory: Any, account_id: str = "acc-owner") -> None:
    async with session_scope(session_factory) as session:
        await accounts_repo.upsert(
            session,
            profile=AtlassianProfile(account_id, "Власник", None, None),
            tokens=TokenSet(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=("read:jira-work",),
            ),
            cloud_id="cloud-id-123",
        )


def _mock_register(settings: Settings, ids: list[int]) -> Any:
    return respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(
            200,
            json={
                "webhookRegistrationResult": [
                    {"createdWebhookId": webhook_id} for webhook_id in ids
                ]
            },
        )
    )


# --- payload shape ---------------------------------------------------


def test_jql_filter_uses_only_supported_syntax() -> None:
    # Dynamic webhooks accept just project/issueKey/... with =, !=, IN, NOT IN.
    assert webhooks.build_jql_filter(["ops", "FEST"]) == 'project IN ("OPS", "FEST")'


def test_one_webhook_carries_every_event_we_care_about() -> None:
    """Jira allows five webhooks per app, so we do not spend two per chunk."""
    definitions = webhooks.desired_webhooks(["FEST"])
    assert len(definitions) == 1
    events = {event for definition in definitions for event in definition["events"]}
    assert "jira:issue_updated" in events
    assert "comment_created" in events
    # Attachment events are not offered by Jira for dynamic webhooks.
    assert not any(event.startswith("attachment") for event in events)


def test_no_projects_means_no_webhooks() -> None:
    assert webhooks.desired_webhooks([]) == []


def test_renewal_is_due_only_near_expiry() -> None:
    now = datetime(2026, 8, 3, tzinfo=UTC)
    fresh = WebhookRegistration(
        jira_webhook_id=1, jql_filter="x", events=[], expires_at=now + timedelta(days=20)
    )
    stale = WebhookRegistration(
        jira_webhook_id=2, jql_filter="x", events=[], expires_at=now + timedelta(days=3)
    )
    assert not webhooks.needs_renewal([fresh], now=now)
    assert webhooks.needs_renewal([fresh, stale], now=now)


# --- registration ----------------------------------------------------


@respx.mock
async def test_registration_stores_the_ids_jira_returns(
    session_factory: Any, settings: Settings
) -> None:
    route = _mock_register(settings, [101, 102])
    async with httpx.AsyncClient() as http, session_scope(session_factory) as session:
        result = await webhooks.register(
            _client(settings, http),
            session,
            url=settings.jira_webhook_url,
            projects=["FEST"],
        )

    assert result.created == [101]
    assert result.ok
    body = json.loads(route.calls[0].request.content)
    assert body["url"] == settings.jira_webhook_url
    assert body["webhooks"][0]["jqlFilter"] == 'project IN ("FEST")'

    async with session_scope(session_factory) as session:
        stored = await webhooks.list_registrations(session)
    assert [row.jira_webhook_id for row in stored] == [101]
    # Jira gives dynamic webhooks 30 days.
    assert stored[0].expires_at > datetime.now(UTC) + timedelta(days=29)


@respx.mock
async def test_a_rejected_webhook_is_logged_not_stored(
    session_factory: Any, settings: Settings
) -> None:
    respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(
            200,
            json={
                "webhookRegistrationResult": [
                    {"errors": ["The JQL filter is not supported"]},
                ]
            },
        )
    )
    async with httpx.AsyncClient() as http, session_scope(session_factory) as session:
        result = await webhooks.register(
            _client(settings, http), session, url="https://x.test/hook", projects=["FEST"]
        )
    assert result.created == []
    assert not result.ok
    # The refusal travels back rather than only reaching the log.
    assert result.errors == ["The JQL filter is not supported"]


@respx.mock
async def test_refresh_extends_the_expiry(session_factory: Any, settings: Settings) -> None:
    _mock_register(settings, [1, 2])
    async with httpx.AsyncClient() as http, session_scope(session_factory) as session:
        await webhooks.register(
            _client(settings, http), session, url="https://x.test/hook", projects=["FEST"]
        )

    new_expiry_ms = int((datetime.now(UTC) + timedelta(days=30)).timestamp() * 1000)
    route = respx.put(f"{settings.jira_api_base}/rest/api/3/webhook/refresh").mock(
        return_value=httpx.Response(200, json={"expirationDate": new_expiry_ms})
    )

    async with httpx.AsyncClient() as http, session_scope(session_factory) as session:
        expires_at = await webhooks.refresh(_client(settings, http), session)

    assert expires_at is not None
    assert json.loads(route.calls[0].request.content)["webhookIds"] == [1]

    async with session_scope(session_factory) as session:
        stored = await webhooks.list_registrations(session)
    assert all(row.expires_at == expires_at for row in stored)


@respx.mock
async def test_refresh_without_registrations_does_nothing(
    session_factory: Any, settings: Settings
) -> None:
    route = respx.put(f"{settings.jira_api_base}/rest/api/3/webhook/refresh")
    async with httpx.AsyncClient() as http, session_scope(session_factory) as session:
        assert await webhooks.refresh(_client(settings, http), session) is None
    assert route.call_count == 0


# --- service layer ---------------------------------------------------


@respx.mock
async def test_ensure_registered_needs_a_connected_account(
    session_factory: Any, settings: Settings
) -> None:
    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)
    assert state.reason == "no_account"


@respx.mock
async def test_ensure_registered_registers_once(session_factory: Any, settings: Settings) -> None:
    await _connect_owner(session_factory)
    route = _mock_register(settings, [11, 12])

    async with httpx.AsyncClient() as http:
        first = await ensure_registered(settings, session_factory, http)
        second = await ensure_registered(settings, session_factory, http)

    assert first.reason == "registered"
    assert first.registered == 1
    assert second.reason == "already_registered"
    assert route.call_count == 1


@respx.mock
async def test_subscribed_projects_widen_the_filter(
    session_factory: Any, settings: Settings
) -> None:
    """A /watch on a project outside JIRA_WATCHED_PROJECTS must still arrive."""
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=42, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="EXTRA",
            events=["issue_updated"],
        )

    route = _mock_register(settings, [21, 22])
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    body = json.loads(route.calls[0].request.content)
    covered = body["webhooks"][0]["jqlFilter"]
    assert '"EXTRA"' in covered and '"OPS"' in covered and '"PROJ"' in covered


@respx.mock
async def test_changed_project_list_replaces_the_registration(
    session_factory: Any, settings: Settings
) -> None:
    await _connect_owner(session_factory)
    # Jira hands out fresh ids for the replacement pair.
    respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "webhookRegistrationResult": [
                        {"createdWebhookId": 31},
                        {"createdWebhookId": 32},
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "webhookRegistrationResult": [
                        {"createdWebhookId": 33},
                        {"createdWebhookId": 34},
                    ]
                },
            ),
        ]
    )
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    delete_route = respx.delete(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(202)
    )
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=43, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="NEW",
            events=["issue_updated"],
        )

    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason == "registered"
    # The old pair is removed only after the new one is accepted.
    import json as _json

    assert _json.loads(delete_route.calls[0].request.content)["webhookIds"] == [31]
    async with session_scope(session_factory) as session:
        stored = await webhooks.list_registrations(session)
    assert [row.jira_webhook_id for row in stored] == [33]


@respx.mock
async def test_renew_registers_when_nothing_exists_yet(
    session_factory: Any, settings: Settings
) -> None:
    await _connect_owner(session_factory)
    route = _mock_register(settings, [41, 42])

    async with httpx.AsyncClient() as http:
        state = await renew(settings, session_factory, http)

    assert state.reason == "registered"
    assert route.called


@respx.mock
async def test_renew_extends_existing_webhooks(session_factory: Any, settings: Settings) -> None:
    await _connect_owner(session_factory)
    _mock_register(settings, [51, 52])
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    respx.put(f"{settings.jira_api_base}/rest/api/3/webhook/refresh").mock(
        return_value=httpx.Response(
            200,
            json={
                "expirationDate": int((datetime.now(UTC) + timedelta(days=30)).timestamp() * 1000)
            },
        )
    )
    async with httpx.AsyncClient() as http:
        state = await renew(settings, session_factory, http)

    assert state.renewed
    assert state.reason == "renewed"


@respx.mock
async def test_jira_errors_do_not_crash_the_daily_job(
    session_factory: Any, settings: Settings
) -> None:
    await _connect_owner(session_factory)
    _mock_register(settings, [61, 62])
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    respx.put(f"{settings.jira_api_base}/rest/api/3/webhook/refresh").mock(
        return_value=httpx.Response(500)
    )
    async with httpx.AsyncClient() as http:
        state = await renew(settings, session_factory, http)

    assert state.reason == "error"


# --- which projects get webhooks --------------------------------------


@pytest.mark.parametrize(
    ("jql", "expected"),
    [
        ("project IN (SF, LOKAL) AND status = Done", ["SF", "LOKAL"]),
        ("project = FEST AND assignee = currentUser()", ["FEST"]),
        ("project in (fest, ops)", ["FEST", "OPS"]),
        ('project = "My Proj"', ["MY PROJ"]),
        ('project IN ("My Proj", ops)', ["MY PROJ", "OPS"]),
        ("assignee = currentUser() AND resolution IS EMPTY", []),
        ("", []),
    ],
)
def test_projects_are_read_out_of_jql(jql: str, expected: list[str]) -> None:
    assert webhooks.extract_projects_from_jql(jql) == expected


@respx.mock
async def test_a_jql_subscription_widens_the_webhook_filter(
    session_factory: Any, settings: Settings
) -> None:
    """The whole point: a JQL subscription must still receive events."""
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=51, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="jql",
            target_value="project IN (SF, LOKAL) AND status = Done",
            events=["issue_updated"],
        )

    route = _mock_register(settings, [71, 72])
    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason == "registered"
    body = json.loads(route.calls[0].request.content)
    # OPS and PROJ come from JIRA_WATCHED_PROJECTS in the test env.
    covered = body["webhooks"][0]["jqlFilter"]
    assert all(f'"{key}"' in covered for key in ("LOKAL", "OPS", "PROJ", "SF"))


@respx.mock
async def test_an_issue_subscription_contributes_its_project(
    session_factory: Any, settings: Settings
) -> None:
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=52, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="issue",
            target_value="ABC-42",
            events=["issue_updated"],
        )

    route = _mock_register(settings, [73, 74])
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    assert "ABC" in json.loads(route.calls[0].request.content)["webhooks"][0]["jqlFilter"]


@respx.mock
async def test_a_jql_without_projects_falls_back_to_every_visible_one(
    session_factory: Any, settings: Settings
) -> None:
    """`assignee = currentUser()` names no project, so listen to all of them."""
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=53, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="jql",
            target_value="assignee = currentUser()",
            events=["issue_updated"],
        )

    respx.get(f"{settings.jira_api_base}/rest/api/3/project/search").mock(
        return_value=httpx.Response(
            200, json={"values": [{"key": "AAA"}, {"key": "BBB"}], "isLast": True}
        )
    )
    route = _mock_register(settings, [75, 76])
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    jql_filter = json.loads(route.calls[0].request.content)["webhooks"][0]["jqlFilter"]
    assert "AAA" in jql_filter
    assert "BBB" in jql_filter


@respx.mock
async def test_disabled_subscriptions_do_not_widen_the_filter(
    session_factory: Any, settings: Settings
) -> None:
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=54, chat_type="private", title=None
        )
        paused = await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="GONE",
            events=["issue_updated"],
        )
        await subs_repo.update_settings(session, paused, enabled=False)

    route = _mock_register(settings, [77, 78])
    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    assert "GONE" not in json.loads(route.calls[0].request.content)["webhooks"][0]["jqlFilter"]


@respx.mock
async def test_a_token_without_the_webhook_scope_is_named_as_the_cause(
    session_factory: Any, settings: Settings
) -> None:
    """Adding the scope in the console does nothing until the user reconnects."""
    await _connect_owner(session_factory)  # scopes: read:jira-work only
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=61, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="FEST",
            events=["issue_updated"],
        )

    respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(401)
    )
    # A 401 makes the client refresh once before giving up.
    respx.post("https://auth.atlassian.com/oauth/token").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "at-new",
                "refresh_token": "rt-new",
                "expires_in": 3600,
                "scope": "read:jira-work",
            },
        )
    )

    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason == "scope_missing"


@respx.mock
async def test_other_registration_errors_keep_jiras_own_message(
    session_factory: Any, settings: Settings
) -> None:
    async with session_scope(session_factory) as session:
        await accounts_repo.upsert(
            session,
            profile=AtlassianProfile("acc-owner", "Власник", None, None),
            tokens=TokenSet(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                # This one *does* have the scope, so 500 is not about scopes.
                scopes=("read:jira-work", "manage:jira-webhook"),
            ),
            cloud_id="cloud-id-123",
        )
        chat = await chats_repo.upsert(
            session, telegram_chat_id=62, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="FEST",
            events=["issue_updated"],
        )

    respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(500)
    )

    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason.startswith("error:")


# --- the filter Jira has to parse -------------------------------------


def test_project_keys_are_quoted() -> None:
    """An unquoted key that is a JQL keyword makes Jira refuse everything."""
    assert webhooks.build_jql_filter(["not", "in"]) == 'project IN ("NOT", "IN")'


def test_a_project_name_with_a_space_survives() -> None:
    assert webhooks.build_jql_filter(["My Proj"]) == 'project IN ("MY PROJ")'


@respx.mock
async def test_a_filter_subscription_contributes_the_filters_projects(
    session_factory: Any, settings: Settings
) -> None:
    """Otherwise it would fall back to every visible project."""
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=71, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="filter",
            target_value="10001",
            events=["issue_updated"],
        )

    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(
            200, json={"id": "10001", "name": "Баги", "jql": "project = FEST AND type = Bug"}
        )
    )
    discovery = respx.get(f"{settings.jira_api_base}/rest/api/3/project/search")
    route = _mock_register(settings, [81, 82])

    async with httpx.AsyncClient() as http:
        await ensure_registered(settings, session_factory, http)

    assert discovery.call_count == 0  # no need to list every project
    body = json.loads(route.calls[0].request.content)
    assert '"FEST"' in body["webhooks"][0]["jqlFilter"]


def test_projects_are_split_across_webhooks_not_dropped() -> None:
    """52 projects must all be covered, not truncated to the first 25."""
    projects = [f"P{index:02d}" for index in range(52)]
    definitions = webhooks.desired_webhooks(projects)

    covered = {
        key.strip('"')
        for definition in definitions
        for key in definition["jqlFilter"].removeprefix("project IN (").rstrip(")").split(", ")
    }
    assert covered == set(projects)
    # 52 projects fit in three webhooks, well under Jira's limit of five.
    assert len(definitions) == 3


def test_explicit_projects_come_first_so_they_survive_a_cap() -> None:
    subscribed = ["SF", "LOKAL"]
    chunks = webhooks.project_chunks(subscribed + [f"OTHER{i}" for i in range(200)])
    assert chunks[0][:2] == ["SF", "LOKAL"]
    assert len(chunks) == webhooks.MAX_FILTER_CHUNKS


@respx.mock
async def test_a_site_with_many_projects_still_covers_the_subscribed_one(
    session_factory: Any, settings: Settings
) -> None:
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=81, chat_type="private", title=None
        )
        # A JQL that names no project forces the "every project" fallback.
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="jql",
            target_value="status = Done",
            events=["issue_updated"],
        )
    respx.get(f"{settings.jira_api_base}/rest/api/3/project/search").mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"key": f"P{index:02d}"} for index in range(40)], "isLast": True},
        )
    )
    route = respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(
            200,
            json={
                "webhookRegistrationResult": [
                    {"createdWebhookId": 100 + index} for index in range(2)
                ]
            },
        )
    )

    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason == "registered"
    body = json.loads(route.calls[0].request.content)
    all_filters = " ".join(item["jqlFilter"] for item in body["webhooks"])
    # OPS and PROJ come from JIRA_WATCHED_PROJECTS and lead the list.
    assert '"OPS"' in all_filters
    assert '"PROJ"' in all_filters
    assert '"P39"' in all_filters


@respx.mock
async def test_room_is_made_when_jiras_five_webhook_cap_would_be_hit(
    session_factory: Any, settings: Settings
) -> None:
    """Registering before deleting only works while both sets fit."""
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=91, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="jql",
            target_value="status = Done",
            events=["issue_updated"],
        )
        # Three webhooks already registered.
        for webhook_id in (1, 2, 3):
            session.add(
                WebhookRegistration(
                    jira_webhook_id=webhook_id,
                    jql_filter='project IN ("OLD")',
                    events=["jira:issue_updated"],
                    expires_at=datetime.now(UTC) + timedelta(days=20),
                )
            )

    respx.get(f"{settings.jira_api_base}/rest/api/3/project/search").mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"key": f"P{index:02d}"} for index in range(60)], "isLast": True},
        )
    )
    delete_route = respx.delete(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(202)
    )
    register_route = respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(
            200,
            json={
                "webhookRegistrationResult": [
                    {"createdWebhookId": 200 + index} for index in range(3)
                ]
            },
        )
    )

    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason == "registered"
    # The old set is gone before the new one is asked for.
    assert delete_route.calls[0].request is not None
    assert register_route.called
    assert json.loads(delete_route.calls[0].request.content)["webhookIds"] == [1, 2, 3]


@respx.mock
async def test_a_site_bigger_than_the_webhooks_is_reported_as_partial(
    session_factory: Any, settings: Settings
) -> None:
    """125 projects is the ceiling; beyond it some events cannot arrive."""
    await _connect_owner(session_factory)
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=101, chat_type="private", title=None
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="jql",
            target_value="status = Done",
            events=["issue_updated"],
        )

    # Three distinct pages: the site has more projects than the cap allows.
    respx.get(f"{settings.jira_api_base}/rest/api/3/project/search").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "values": [
                        {"key": f"P{index:03d}"} for index in range(page * 50, page * 50 + 50)
                    ],
                    "isLast": False,
                },
            )
            for page in range(3)
        ]
    )
    respx.post(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(
            200,
            json={
                "webhookRegistrationResult": [
                    {"createdWebhookId": 300 + index} for index in range(5)
                ]
            },
        )
    )

    async with httpx.AsyncClient() as http:
        state = await ensure_registered(settings, session_factory, http)

    assert state.reason == "registered_partial"
    assert state.registered == 5
