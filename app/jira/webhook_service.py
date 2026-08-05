"""Keeping the instance-wide webhooks alive.

Runs in the worker: registration on startup when nothing is registered yet,
and a daily renewal so the 30-day expiry never catches up with us.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import subscriptions as subs_repo
from app.jira import webhooks
from app.jira.client import JiraClient, JiraError
from app.jira.tokens import AccountRevokedError, DbTokenProvider
from app.logging_setup import get_logger

log = get_logger(__name__)


# Where the last registration outcome is left for /status to read.
LAST_STATE_KEY = "webhooks:last_state"
LAST_STATE_TTL_SEC = 7 * 24 * 3600


@dataclass(frozen=True, slots=True)
class WebhookState:
    registered: int
    renewed: bool
    reason: str = ""


class StateStore(Protocol):
    """Just the Redis calls the diagnostics use."""

    async def get(self, key: str) -> Any: ...

    async def set(self, key: str, value: str, ex: int | None = None) -> Any: ...


async def remember_state(redis: StateStore | None, state: WebhookState) -> None:
    """Publish the outcome so `/status` can explain a silent bot."""
    if redis is None:
        return
    with suppress(Exception):  # diagnostics must never break registration
        await redis.set(LAST_STATE_KEY, state.reason, ex=LAST_STATE_TTL_SEC)


async def last_state(redis: StateStore | None) -> str:
    if redis is None:
        return ""
    try:
        raw = await redis.get(LAST_STATE_KEY)
    except Exception:
        return ""
    if raw is None:
        return ""
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def registrar_lacks_webhook_scope(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> bool:
    """Was the registrar's token issued before we asked for webhook access?

    Scopes are baked into a token: adding `manage:jira-webhook` to the app
    later does nothing until the user reconnects, and Jira just answers 401.
    """
    async with session_scope(session_factory) as session:
        account = None
        if settings.jira_webhook_owner_account_id:
            account = await accounts_repo.get_by_atlassian_id(
                session, settings.jira_webhook_owner_account_id
            )
        account = account or await accounts_repo.first_active(session)
        if account is None:
            return False
        return WEBHOOK_SCOPE not in set(account.scopes)


async def _registrar_client(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
) -> JiraClient | None:
    """Client for the account that owns the app, when we can find one."""
    async with session_scope(session_factory) as session:
        account = None
        if settings.jira_webhook_owner_account_id:
            account = await accounts_repo.get_by_atlassian_id(
                session, settings.jira_webhook_owner_account_id
            )
            if account is None:
                log.warning(
                    "webhook_owner_not_connected",
                    atlassian_account_id=settings.jira_webhook_owner_account_id,
                )
        if account is None:
            account = await accounts_repo.first_active(session)
            if account is not None and settings.jira_webhook_owner_account_id:
                log.warning("webhook_owner_fallback")
        if account is None:
            return None
        account_id = account.id
        cloud_id = account.cloud_id

    provider = DbTokenProvider(account_id, session_factory, http, settings)
    return JiraClient(http, settings, provider, cloud_id=cloud_id)


# Registering for every visible project is the last resort; the ceiling is
# what the webhook filters can hold (5 webhooks x 25 projects).
MAX_FALLBACK_PROJECTS = webhooks.MAX_WEBHOOKS_PER_APP * webhooks.MAX_FILTER_PROJECTS

WEBHOOK_SCOPE = "manage:jira-webhook"


async def watched_projects(
    settings: Settings,
    session: AsyncSession,
    client: JiraClient | None = None,
) -> list[str]:
    """Which projects the instance webhooks must cover.

    Subscriptions are the source of truth — `JIRA_WATCHED_PROJECTS` is only an
    optional seed. A JQL or filter subscription contributes the projects named
    inside its query; when nothing names a project (say `assignee =
    currentUser()`), the webhook is registered for every project the app owner
    can browse, because otherwise those events would never arrive at all.
    """
    # Explicit first: if the site has more projects than the webhooks can
    # cover, the ones someone actually subscribed to must not be the ones cut.
    explicit: list[str] = [key.upper() for key in settings.watched_projects]
    needs_everything = False

    for target_type, target_value in await subs_repo.enabled_targets(session):
        if target_type == "project":
            explicit.append(target_value.upper())
        elif target_type == "issue":
            key = target_value.upper()
            if "-" in key:
                explicit.append(key.rsplit("-", 1)[0])
        elif target_type == "jql":
            named = webhooks.extract_projects_from_jql(target_value)
            if named:
                explicit.extend(named)
            else:
                needs_everything = True
        elif target_type == "filter":
            named = await _projects_of_filter(client, target_value)
            if named:
                explicit.extend(named)
            else:
                needs_everything = True

    projects: list[str] = []
    for key in explicit:
        if key and key not in projects:
            projects.append(key)

    if needs_everything and client is not None:
        try:
            visible = await client.list_project_keys(limit=MAX_FALLBACK_PROJECTS)
        except (JiraError, AccountRevokedError) as exc:
            log.warning("project_discovery_failed", error=str(exc))
        else:
            if len(visible) >= MAX_FALLBACK_PROJECTS:
                # Beyond this the filters cannot hold them all; say so rather
                # than leave projects quietly uncovered.
                log.warning("project_discovery_truncated", limit=MAX_FALLBACK_PROJECTS)
            for key in sorted(visible):
                upper = key.upper()
                if upper not in projects:
                    projects.append(upper)

    return projects


async def _projects_of_filter(client: JiraClient | None, filter_id: str) -> list[str]:
    """Projects named inside a saved filter's JQL.

    Without this a filter subscription would fall back to "every project",
    which makes the webhook filter huge for no reason.
    """
    if client is None:
        return []
    try:
        saved = await client.get_filter(filter_id)
    except (JiraError, AccountRevokedError) as exc:
        log.warning("filter_projects_unavailable", filter_id=filter_id, error=str(exc))
        return []
    return webhooks.extract_projects_from_jql(saved.jql or "")


async def ensure_registered(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    *,
    force: bool = False,
    redis: StateStore | None = None,
) -> WebhookState:
    """Register the webhook set if it is missing or the project list changed."""
    client = await _registrar_client(settings, session_factory, http)

    async with session_scope(session_factory) as session:
        existing = await webhooks.list_registrations(session)
        projects = await watched_projects(settings, session, client)

    if not projects:
        state = WebhookState(0, False, reason="no_projects")
        await remember_state(redis, state)
        return state

    desired_filters = {
        definition["jqlFilter"] for definition in webhooks.desired_webhooks(projects)
    }
    filters_match = (
        bool(existing) and {registration.jql_filter for registration in existing} == desired_filters
    )
    if existing and filters_match and not force:
        state = WebhookState(len(existing), False, reason="already_registered")
        await remember_state(redis, state)
        return state

    if client is None:
        log.warning("webhook_registration_skipped", reason="no_connected_account")
        state = WebhookState(0, False, reason="no_account")
        await remember_state(redis, state)
        return state

    stale = [registration.jira_webhook_id for registration in existing]
    desired = webhooks.desired_webhooks(projects)

    if stale and len(stale) + len(desired) > webhooks.MAX_WEBHOOKS_PER_APP:
        # Jira caps the total per app, so the replacement cannot coexist with
        # what is there: make room first and accept a gap of a second.
        log.info("webhooks_making_room", existing=len(stale), wanted=len(desired))
        try:
            async with session_scope(session_factory) as session:
                await webhooks.unregister(client, session, stale)
        except (JiraError, AccountRevokedError) as exc:
            log.error("webhook_cleanup_failed", error=str(exc))
        stale = []

    try:
        async with session_scope(session_factory) as session:
            # Register first: deleting the working set before the replacement
            # is accepted leaves the bot silent when Jira refuses the new one.
            result = await webhooks.register(
                client, session, url=settings.jira_webhook_url, projects=projects
            )
            if result.ok:
                # Whatever Jira just handed us stays, even in the unlikely
                # case an id repeats.
                doomed = [value for value in stale if value not in result.created]
                await webhooks.unregister(client, session, doomed)
    except (JiraError, AccountRevokedError) as exc:
        log.error("webhook_registration_error", error=str(exc))
        reason = f"error: {exc}"[:200]
        if await registrar_lacks_webhook_scope(settings, session_factory):
            # Far more likely than anything else, and actionable.
            reason = "scope_missing"
        state = WebhookState(0, False, reason=reason)
        await remember_state(redis, state)
        return state

    if not result.ok:
        # Jira answers 200 while refusing every webhook, so "registered: 0"
        # would look like success. Report what it actually said.
        reason = "rejected: " + "; ".join(result.errors)
        log.error("webhook_registration_rejected", errors=result.errors, projects=projects)
        state = WebhookState(0, False, reason=reason[:200])
        await remember_state(redis, state)
        return state

    # At the ceiling the site has more projects than the webhooks can hold,
    # so subscriptions that watch "everything" miss the remainder.
    complete = len(projects) < MAX_FALLBACK_PROJECTS
    state = WebhookState(
        len(result.created), False, reason="registered" if complete else "registered_partial"
    )
    await remember_state(redis, state)
    return state


async def renew(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
) -> WebhookState:
    """Daily job: extend the 30-day expiry of every registered webhook."""
    client = await _registrar_client(settings, session_factory, http)
    if client is None:
        return WebhookState(0, False, reason="no_account")

    try:
        async with session_scope(session_factory) as session:
            expires_at = await webhooks.refresh(client, session)
    except (JiraError, AccountRevokedError) as exc:
        log.error("webhook_refresh_error", error=str(exc))
        return WebhookState(0, False, reason="error")

    if expires_at is None:
        # Nothing registered yet — do it now instead of waiting a day.
        return await ensure_registered(settings, session_factory, http)
    return WebhookState(0, True, reason="renewed")
