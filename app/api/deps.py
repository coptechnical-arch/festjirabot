"""Shared plumbing for the HTTP endpoints."""

from __future__ import annotations

from arq import ArqRedis
from fastapi import Request

from app.queue import connect_queue


async def resolve_queue(request: Request) -> ArqRedis | None:
    """The job queue, reconnecting if it was not available at startup.

    The API binds its port whether or not Redis answered, so every endpoint
    that enqueues has to be able to pick the connection up later.
    """
    queue: ArqRedis | None = getattr(request.app.state, "redis", None)
    if queue is not None:
        return queue

    queue = await connect_queue(request.app.state.settings)
    request.app.state.redis = queue
    return queue
