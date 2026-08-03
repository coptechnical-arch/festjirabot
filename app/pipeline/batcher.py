"""Batching noisy issues into a single message.

A subscription with `batch_window_sec > 0` does not send immediately: event
ids pile up in a Redis list keyed by chat + subscription + issue, and one
deferred job flushes them into a single card. Five edits in five minutes then
arrive as one message instead of five.

The `deliveries` row is still claimed per event before buffering, so the
idempotency guarantee is unchanged.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from redis.asyncio import Redis

from app.pipeline.inbox import FieldChange, ParsedEvent

BATCH_PREFIX = "batch:"
# Buffers outlive their window a little, so a late flush still finds them.
BUFFER_TTL_MARGIN_SEC = 300


def buffer_key(chat_id: int, subscription_id: int, issue_key: str) -> str:
    return f"{BATCH_PREFIX}{chat_id}:{subscription_id}:{issue_key}"


@dataclass(frozen=True, slots=True)
class BufferedItem:
    """One event parked in a batch buffer."""

    event_id: int
    delivery_id: int


async def add(redis: Redis, key: str, item: BufferedItem, *, window_sec: int) -> int:
    """Append to the buffer and return its new length.

    A length of 1 means this call opened the window and should schedule the
    flush; later calls just join the pending one.
    """
    payload = json.dumps({"event_id": item.event_id, "delivery_id": item.delivery_id})
    length = await redis.rpush(key, payload)  # type: ignore[misc]
    await redis.expire(key, window_sec + BUFFER_TTL_MARGIN_SEC)
    return int(length)


async def drain(redis: Redis, key: str) -> list[BufferedItem]:
    """Take everything out of the buffer atomically enough for one flush."""
    raw = await redis.lrange(key, 0, -1)  # type: ignore[misc]
    await redis.delete(key)
    items: list[BufferedItem] = []
    for entry in raw:
        try:
            data = json.loads(entry)
            items.append(
                BufferedItem(event_id=int(data["event_id"]), delivery_id=int(data["delivery_id"]))
            )
        except (ValueError, KeyError, TypeError):
            continue
    return items


def merge_changes(events: Sequence[ParsedEvent]) -> list[FieldChange]:
    """Collapse a series of changes per field: first `from`, last `to`.

    Five status moves become one line showing where the issue started and
    where it ended up; fields that returned to their original value drop out.
    """
    order: list[str] = []
    first_from: dict[str, str | None] = {}
    last_to: dict[str, str | None] = {}
    labels: dict[str, str] = {}

    for event in events:
        for change in event.changes:
            key = change.field_id.lower()
            if key not in first_from:
                order.append(key)
                first_from[key] = change.from_string
                labels[key] = change.field
            last_to[key] = change.to_string

    merged: list[FieldChange] = []
    for key in order:
        if first_from[key] == last_to[key]:
            continue
        merged.append(
            FieldChange(
                field=labels[key],
                field_id=key,
                from_string=first_from[key],
                to_string=last_to[key],
            )
        )
    return merged


def summarize(events: Sequence[ParsedEvent]) -> tuple[int, int, list[str]]:
    """(update count, comment count, distinct actor ids) for the footer."""
    updates = sum(1 for event in events if event.group in ("issue_updated", "attachment"))
    comments = sum(1 for event in events if event.group == "comment")
    actors: list[str] = []
    for event in events:
        if event.actor_account_id and event.actor_account_id not in actors:
            actors.append(event.actor_account_id)
    return updates, comments, actors
