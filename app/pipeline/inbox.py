"""Webhook intake: parse just enough to deduplicate and route later.

Jira retries a delivery it considers failed, and a worker job can be retried
too, so every event gets a stable `dedup_key` and is stored once. The payload
is kept verbatim — the *content* of a card is always re-fetched with the
subscriber's own token, never taken from here.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import EventInbox

# Webhook event names -> the subscription event key users choose.
EVENT_GROUPS: dict[str, str] = {
    "jira:issue_created": "issue_created",
    "jira:issue_updated": "issue_updated",
    "jira:issue_deleted": "issue_deleted",
    "comment_created": "comment",
    "comment_updated": "comment",
    "comment_deleted": "comment",
}

# Attachment changes have no dedicated dynamic-webhook event; Jira reports them
# in the issue changelog instead, so they are recognised by field name.
ATTACHMENT_FIELDS = frozenset({"Attachment", "attachment"})


@dataclass(frozen=True, slots=True)
class FieldChange:
    """One changelog item, as shown on the card."""

    field: str
    field_id: str
    from_string: str | None
    to_string: str | None


@dataclass(slots=True)
class ParsedEvent:
    """The routing-relevant slice of a webhook payload."""

    webhook_event: str
    issue_key: str | None
    issue_id: str | None
    actor_account_id: str | None
    dedup_key: str
    changed_fields: list[str] = field(default_factory=list)
    changed_field_names: list[str] = field(default_factory=list)
    changes: list[FieldChange] = field(default_factory=list)
    changelog_id: str | None = None
    comment_id: str | None = None
    timestamp: int | None = None

    @property
    def group(self) -> str:
        """Subscription-level event key (`issue_updated`, `comment`, …)."""
        if self.is_attachment_change:
            return "attachment"
        return EVENT_GROUPS.get(self.webhook_event, self.webhook_event)

    @property
    def is_attachment_change(self) -> bool:
        return self.webhook_event == "jira:issue_updated" and bool(
            ATTACHMENT_FIELDS.intersection(self.changed_field_names)
        )

    @property
    def project_key(self) -> str | None:
        if not self.issue_key or "-" not in self.issue_key:
            return None
        return self.issue_key.rsplit("-", 1)[0].upper()


def parse_event(payload: dict[str, Any]) -> ParsedEvent:
    """Extract routing fields from a raw Jira webhook body."""
    webhook_event = str(payload.get("webhookEvent") or "")
    issue = payload.get("issue") or {}
    changelog = payload.get("changelog") or {}
    comment = payload.get("comment") or {}

    items = changelog.get("items") if isinstance(changelog, dict) else None
    changed_fields: list[str] = []
    changed_field_names: list[str] = []
    changes: list[FieldChange] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("field")
            field_id = item.get("fieldId") or name
            if field_id:
                changed_fields.append(str(field_id))
            if name:
                changed_field_names.append(str(name))
            if name or field_id:
                changes.append(
                    FieldChange(
                        field=str(name or field_id),
                        field_id=str(field_id or name),
                        from_string=_as_text(item.get("fromString")),
                        to_string=_as_text(item.get("toString")),
                    )
                )

    actor = payload.get("user") or comment.get("author") or {}

    parsed = ParsedEvent(
        webhook_event=webhook_event,
        issue_key=str(issue.get("key")) if issue.get("key") else None,
        issue_id=str(issue.get("id")) if issue.get("id") else None,
        actor_account_id=str(actor.get("accountId")) if actor.get("accountId") else None,
        dedup_key="",
        changed_fields=changed_fields,
        changed_field_names=changed_field_names,
        changes=changes,
        changelog_id=str(changelog.get("id")) if changelog.get("id") else None,
        comment_id=str(comment.get("id")) if comment.get("id") else None,
        timestamp=payload.get("timestamp") if isinstance(payload.get("timestamp"), int) else None,
    )
    parsed.dedup_key = build_dedup_key(parsed)
    return parsed


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def build_dedup_key(event: ParsedEvent) -> str:
    """sha256 over event type, issue, timestamp and the change identifier.

    Comments have no changelog id, so the comment id takes that slot.
    """
    discriminator = event.changelog_id or event.comment_id or ""
    raw = "|".join(
        [
            event.webhook_event,
            event.issue_id or event.issue_key or "",
            str(event.timestamp or ""),
            discriminator,
        ]
    )
    return hashlib.sha256(raw.encode()).hexdigest()


async def store_event(
    session: AsyncSession, payload: dict[str, Any], parsed: ParsedEvent
) -> int | None:
    """Insert the event, returning its id, or None when it is a duplicate."""
    stmt = (
        insert(EventInbox)
        .values(
            dedup_key=parsed.dedup_key,
            webhook_event=parsed.webhook_event,
            issue_key=parsed.issue_key,
            actor_account_id=parsed.actor_account_id,
            payload=payload,
        )
        .on_conflict_do_nothing(index_elements=[EventInbox.dedup_key])
        .returning(EventInbox.id)
    )
    result = await session.execute(stmt)
    event_id = result.scalar_one_or_none()
    return int(event_id) if event_id is not None else None


async def unprocessed_event_id(session: AsyncSession, dedup_key: str) -> int | None:
    """Id of a stored event nobody has processed yet, if there is one.

    A redelivery is normally just acknowledged, but if the first delivery was
    stored and then failed to reach the queue, dropping the retry would lose
    the event for good — dedup would keep swallowing every attempt.
    """
    result = await session.execute(
        select(EventInbox.id).where(
            EventInbox.dedup_key == dedup_key,
            EventInbox.status == "pending",
        )
    )
    event_id = result.scalar_one_or_none()
    return int(event_id) if event_id is not None else None


async def get_event(session: AsyncSession, event_id: int) -> EventInbox | None:
    result = await session.execute(select(EventInbox).where(EventInbox.id == event_id))
    return result.scalar_one_or_none()
