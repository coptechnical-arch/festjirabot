"""Batch buffering and change merging."""

from __future__ import annotations

from typing import Any

from app.pipeline import batcher
from app.pipeline.inbox import parse_event


class FakeRedisList:
    """Minimal list + expire semantics used by the buffer."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.ttls: dict[str, int] = {}

    async def rpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        values = self.lists.get(key, [])
        return values if end == -1 else values[start : end + 1]

    async def delete(self, key: str) -> int:
        return int(self.lists.pop(key, None) is not None)


def event(
    *,
    changes: list[tuple[str, str | None, str | None]] | None = None,
    kind: str = "jira:issue_updated",
    actor: str = "acc-1",
    timestamp: int = 1,
) -> Any:
    payload: dict[str, Any] = {
        "webhookEvent": kind,
        "timestamp": timestamp,
        "issue": {"id": "1", "key": "PROJ-1"},
        "user": {"accountId": actor},
    }
    if kind == "jira:issue_updated":
        payload["changelog"] = {
            "id": str(timestamp),
            "items": [
                {"field": name, "fieldId": name.lower(), "fromString": before, "toString": after}
                for name, before, after in (changes or [("status", "To Do", "In Progress")])
            ],
        }
    if kind == "comment_created":
        payload["comment"] = {"id": str(timestamp), "author": {"accountId": actor}}
    return parse_event(payload)


# --- buffer ----------------------------------------------------------


def test_buffer_key_is_scoped_to_chat_subscription_and_issue() -> None:
    assert batcher.buffer_key(1, 2, "PROJ-3") == "batch:1:2:PROJ-3"


async def test_first_item_opens_the_window() -> None:
    redis = FakeRedisList()
    key = batcher.buffer_key(1, 2, "PROJ-1")

    first = await batcher.add(
        redis, key, batcher.BufferedItem(event_id=1, delivery_id=10), window_sec=300
    )
    second = await batcher.add(
        redis, key, batcher.BufferedItem(event_id=2, delivery_id=11), window_sec=300
    )

    assert first == 1  # the caller that must schedule the flush
    assert second == 2
    assert redis.ttls[key] > 300  # outlives the window a little


async def test_drain_returns_everything_and_empties_the_buffer() -> None:
    redis = FakeRedisList()
    key = batcher.buffer_key(1, 2, "PROJ-1")
    await batcher.add(redis, key, batcher.BufferedItem(event_id=1, delivery_id=10), window_sec=60)
    await batcher.add(redis, key, batcher.BufferedItem(event_id=2, delivery_id=11), window_sec=60)

    items = await batcher.drain(redis, key)

    assert [(item.event_id, item.delivery_id) for item in items] == [(1, 10), (2, 11)]
    assert await batcher.drain(redis, key) == []


async def test_corrupted_entries_are_ignored() -> None:
    redis = FakeRedisList()
    key = "batch:1:2:PROJ-1"
    redis.lists[key] = ['{"event_id": 1, "delivery_id": 10}', "not json", "{}"]

    items = await batcher.drain(redis, key)

    assert len(items) == 1
    assert items[0].event_id == 1


# --- merging ---------------------------------------------------------


def test_merging_keeps_the_first_source_and_the_last_target() -> None:
    events = [
        event(changes=[("status", "To Do", "In Progress")], timestamp=1),
        event(changes=[("status", "In Progress", "In Review")], timestamp=2),
        event(changes=[("status", "In Review", "Done")], timestamp=3),
    ]

    merged = batcher.merge_changes(events)

    assert len(merged) == 1
    assert merged[0].from_string == "To Do"
    assert merged[0].to_string == "Done"


def test_a_field_that_returns_to_its_original_value_disappears() -> None:
    events = [
        event(changes=[("assignee", "Іван", "Марія")], timestamp=1),
        event(changes=[("assignee", "Марія", "Іван")], timestamp=2),
    ]
    assert batcher.merge_changes(events) == []


def test_distinct_fields_keep_their_order() -> None:
    events = [
        event(changes=[("status", "To Do", "In Progress")], timestamp=1),
        event(changes=[("assignee", None, "Іван")], timestamp=2),
        event(changes=[("priority", "Low", "High")], timestamp=3),
    ]

    merged = batcher.merge_changes(events)

    assert [change.field for change in merged] == ["status", "assignee", "priority"]


def test_one_event_with_several_fields_is_kept_whole() -> None:
    events = [event(changes=[("status", "a", "b"), ("priority", "Low", "High")])]
    assert len(batcher.merge_changes(events)) == 2


def test_summary_counts_updates_comments_and_actors() -> None:
    events = [
        event(timestamp=1, actor="acc-1"),
        event(timestamp=2, actor="acc-2"),
        event(kind="comment_created", timestamp=3, actor="acc-1"),
    ]

    updates, comments, actors = batcher.summarize(events)

    assert (updates, comments) == (2, 1)
    assert actors == ["acc-1", "acc-2"]


def test_attachment_changes_count_as_updates() -> None:
    events = [event(changes=[("Attachment", None, "shot.png")])]
    updates, comments, _actors = batcher.summarize(events)
    assert (updates, comments) == (1, 0)
