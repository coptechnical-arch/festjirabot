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


# One filter stays short enough for Jira to accept; more projects than that
# get their own webhook rather than being dropped. Jira allows at most five
# webhooks per app per user, which is what caps the number of chunks.
MAX_FILTER_PROJECTS = 25
# "A maximum of 5 webhooks is allowed per app per user" — Jira's words.
MAX_WEBHOOKS_PER_APP = 5
MAX_FILTER_CHUNKS = MAX_WEBHOOKS_PER_APP


def build_jql_filter(projects: Sequence[str]) -> str:
    """`project IN ("A", "B")` — the only shape dynamic webhooks accept here.

    Values are quoted: an unquoted key that happens to be a JQL keyword (or a
    project *name* with a space) makes Jira answer "Could not parse JQL" and
    refuse the whole registration.
    """
    quoted = ", ".join(f'"{key}"' for key in _normalise(projects))
    return f"project IN ({quoted})"


def _normalise(projects: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for value in projects:
        key = value.strip().upper()
        if key and key not in seen:
            seen.append(key)
    return seen


def project_chunks(projects: Sequence[str]) -> list[list[str]]:
    """Split the projects across filters, keeping the given order.

    Order matters: the caller puts the projects someone explicitly subscribed
    to first, so if a site has more projects than we can cover, the ones that
    are actually watched are never the ones left out.
    """
    keys = _normalise(projects)
    chunks = [
        keys[start : start + MAX_FILTER_PROJECTS]
        for start in range(0, len(keys), MAX_FILTER_PROJECTS)
    ]
    if len(chunks) > MAX_FILTER_CHUNKS:
        dropped = sum(len(chunk) for chunk in chunks[MAX_FILTER_CHUNKS:])
        log.warning(
            "webhook_projects_dropped",
            dropped=dropped,
            kept=MAX_FILTER_CHUNKS * MAX_FILTER_PROJECTS,
        )
        chunks = chunks[:MAX_FILTER_CHUNKS]
    return chunks


def desired_webhooks(projects: Sequence[str]) -> list[dict[str, Any]]:
    """One webhook per project chunk, carrying every event we care about.

    Splitting issue and comment events into separate webhooks doubled the
    count for no benefit — and Jira allows only five per app per user.
    """
    events = [*ISSUE_EVENTS, *COMMENT_EVENTS]
    return [
        {"events": events, "jqlFilter": build_jql_filter(chunk)}
        for chunk in project_chunks(projects)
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
    projects: Sequence[str],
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
