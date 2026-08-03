"""Short-lived paging state in Redis.

Callback data is capped at 64 bytes, while `nextPageToken` from Jira is long,
so the query state lives in Redis under a short key that the button carries.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass
from typing import Any

from redis.asyncio import Redis

PAGE_TTL_SEC = 900
_PREFIX = "page:"


@dataclass(slots=True)
class PageState:
    """Everything needed to fetch the next page of a search."""

    jql: str
    title: str
    next_page_token: str | None = None
    page: int = 1
    source: str = "jql"  # jql | filter | preset
    source_id: str | None = None


async def save_page(redis: Redis, state: PageState) -> str:
    key = secrets.token_urlsafe(9)
    await redis.set(_PREFIX + key, json.dumps(asdict(state)), ex=PAGE_TTL_SEC)
    return key


async def load_page(redis: Redis, key: str) -> PageState | None:
    raw = await redis.get(_PREFIX + key)
    if raw is None:
        return None
    data: dict[str, Any] = json.loads(raw)
    try:
        return PageState(**data)
    except TypeError:
        return None


async def update_page(redis: Redis, key: str, state: PageState) -> None:
    await redis.set(_PREFIX + key, json.dumps(asdict(state)), ex=PAGE_TTL_SEC)
