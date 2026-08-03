"""Dynamic webhook registration and renewal.

Atlassian allows a single callback URL per app, so the service registers a
small fixed set of instance-wide webhooks and routes events to chats itself.
Registered webhooks expire after 30 days — a daily job calls
PUT /rest/api/3/webhook/refresh to push that date out.

Two constraints from Atlassian's docs shape this module:

* `jqlFilter` accepts only `issueKey, project, issuetype, status, assignee,
  reporter, issue.property, cf[id]` with `=, !=, IN, NOT IN` — hence a plain
  `project IN (...)` filter;
* for non-public OAuth apps events are delivered only when the *registering*
  user is the app owner, so registration runs with a designated account.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import WebhookRegistration
from app.jira.client import JiraClient
from app.logging_setup import get_logger

log = get_logger(__name__)

# Attachment events do not exist for dynamic webhooks; attachment changes
# arrive inside the jira:issue_updated changelog instead.
ISSUE_EVENTS = ("jira:issue_created", "jira:issue_updated", "jira:issue_deleted")
COMMENT_EVENTS = ("comment_created", "comment_updated", "comment_deleted")

WEBHOOK_TTL = timedelta(days=30)
# Renew well before expiry so one failed run cannot silently kill delivery.
RENEW_BEFORE = timedelta(days=7)


# `project = X`, `project in (A, "B")` — enough to learn which projects a JQL
# subscription cares about, so its events actually reach us.
_PROJECT_CLAUSE_RE = re.compile(
    r"\bproject\s*(?:=|in)\s*(\([^)]*\)|\"[^\"]+\"|\'[^\']+\'|[A-Za-z][A-Za-z0-9_]*)",
    re.IGNORECASE,
)


def extract_projects_from_jql(jql: str) -> list[str]:
    """Project keys named in a JQL string.

    Deliberately shallow: a JQL that does not name its projects returns
    nothing, and the caller falls back to a wider registration rather than
    guessing.
    """
    keys: list[str] = []
    for match in _PROJECT_CLAUSE_RE.finditer(jql or ""):
        raw = match.group(1).strip()
        if raw.startswith("("):
            # Split on commas so a quoted multi-word project name stays whole.
            candidates = [part.strip() for part in raw[1:-1].split(",")]
        else:
            candidates = [raw]
        for candidate in candidates:
            key = candidate.strip().strip("\"'").strip().upper()
            if key and key not in keys:
                keys.append(key)
    return keys


# Jira rejects an over-long filter, and a webhook that covers a hundred
# projects is a sign the subscription should name them instead.
MAX_FILTER_PROJECTS = 25


def build_jql_filter(projects: list[str]) -> str:
    """`project IN ("A", "B")` — the only shape dynamic webhooks accept here.

    Values are quoted: an unquoted key that happens to be a JQL keyword (or a
    project *name* with a space) makes Jira answer "Could not parse JQL" and
    refuse the whole registration.
    """
    keys = sorted({value.strip().upper() for value in projects if value.strip()})
    if len(keys) > MAX_FILTER_PROJECTS:
        log.warning(
            "webhook_filter_truncated",
            kept=MAX_FILTER_PROJECTS,
            dropped=len(keys) - MAX_FILTER_PROJECTS,
        )
        keys = keys[:MAX_FILTER_PROJECTS]
    quoted = ", ".join(f'"{key}"' for key in keys)
    return f"project IN ({quoted})"


def desired_webhooks(projects: list[str]) -> list[dict[str, Any]]:
    """Issue and comment webhooks for the watched projects."""
    if not projects:
        return []
    jql = build_jql_filter(projects)
    return [
        {"events": list(ISSUE_EVENTS), "jqlFilter": jql},
        {"events": list(COMMENT_EVENTS), "jqlFilter": jql},
    ]


@dataclass(frozen=True, slots=True)
class RegistrationResult:
    """What Jira made of a registration request."""

    created: list[int]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return bool(self.created)


async def register(
    client: JiraClient,
    session: AsyncSession,
    *,
    url: str,
    projects: list[str],
) -> RegistrationResult:
    """Register the webhook set and remember the ids Jira hands back.

    Jira answers 200 even when it refuses every webhook (an unsupported or
    over-long jqlFilter, say), reporting the reason per entry — so the errors
    travel back to the caller instead of vanishing into the log.
    """
    webhooks = desired_webhooks(projects)
    if not webhooks:
        log.warning("webhook_registration_skipped", reason="no_projects")
        return RegistrationResult([], ["no projects to watch"])

    payload = {"url": url, "webhooks": webhooks}
    response = await client.request("POST", "/rest/api/3/webhook", json=payload)
    results = (response or {}).get("webhookRegistrationResult") or []

    created: list[int] = []
    errors: list[str] = []
    expires_at = datetime.now(UTC) + WEBHOOK_TTL
    for definition, outcome in zip(webhooks, results, strict=False):
        webhook_id = outcome.get("createdWebhookId")
        if webhook_id is None:
            reported = [str(item) for item in (outcome.get("errors") or [])]
            log.error("webhook_registration_failed", errors=reported)
            errors.extend(reported or ["Jira refused the webhook"])
            continue
        session.add(
            WebhookRegistration(
                jira_webhook_id=int(webhook_id),
                jql_filter=definition["jqlFilter"],
                events=definition["events"],
                expires_at=expires_at,
            )
        )
        created.append(int(webhook_id))

    await session.flush()
    log.info("webhooks_registered", count=len(created), projects=projects)
    return RegistrationResult(created, errors)


async def refresh(client: JiraClient, session: AsyncSession) -> datetime | None:
    """Extend every registered webhook. Returns the new expiry, if any."""
    registrations = await list_registrations(session)
    if not registrations:
        return None

    ids = [registration.jira_webhook_id for registration in registrations]
    response = await client.request("PUT", "/rest/api/3/webhook/refresh", json={"webhookIds": ids})
    expires_at = _parse_expiration(response) or datetime.now(UTC) + WEBHOOK_TTL
    for registration in registrations:
        registration.expires_at = expires_at
    await session.flush()
    log.info("webhooks_refreshed", count=len(ids), expires_at=expires_at.isoformat())
    return expires_at


async def list_registrations(session: AsyncSession) -> list[WebhookRegistration]:
    result = await session.execute(select(WebhookRegistration).order_by(WebhookRegistration.id))
    return list(result.scalars().all())


async def remote_webhooks(client: JiraClient) -> list[dict[str, Any]]:
    """GET /rest/api/3/webhook — what Jira currently has for this app."""
    response = await client.request("GET", "/rest/api/3/webhook", params={"maxResults": 100})
    values = (response or {}).get("values") or []
    return list(values)


async def unregister(client: JiraClient, session: AsyncSession, ids: Sequence[int]) -> int:
    """Remove specific webhooks, in Jira and locally."""
    if not ids:
        return 0
    await client.request("DELETE", "/rest/api/3/webhook", json={"webhookIds": list(ids)})
    await session.execute(
        delete(WebhookRegistration).where(WebhookRegistration.jira_webhook_id.in_(list(ids)))
    )
    log.info("webhooks_removed", count=len(ids))
    return len(ids)


def needs_renewal(registrations: list[WebhookRegistration], *, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    for registration in registrations:
        expires_at = registration.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at - RENEW_BEFORE <= now:
            return True
    return False


def _parse_expiration(response: Any) -> datetime | None:
    """Jira returns `expirationDate` as epoch milliseconds."""
    if not isinstance(response, dict):
        return None
    raw = response.get("expirationDate")
    if not isinstance(raw, int | float):
        return None
    seconds = float(raw) / 1000 if raw > 1e11 else float(raw)
    return datetime.fromtimestamp(seconds, tz=UTC)
