"""Liveness/readiness endpoint: verifies Postgres and Redis are reachable.

The result is cached for a few seconds and failures are logged only when the
verdict changes. An unhealthy machine gets probed far more often than the
configured interval — by the platform, by retries, by anything watching it —
and without this each probe would open its own database connection and write
its own log line, turning an outage into a self-inflicted storm.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request, Response
from sqlalchemy import text

from app.logging_setup import get_logger

router = APIRouter(tags=["ops"])
log = get_logger(__name__)

CHECK_TIMEOUT_SEC = 3.0
CACHE_TTL_SEC = 5.0


@dataclass(slots=True)
class _Cached:
    """The last verdict, kept per app so tests stay independent."""

    at: float
    components: dict[str, str]


async def _check_db(request: Request) -> bool:
    factory = request.app.state.session_factory
    async with factory() as session:
        await session.execute(text("SELECT 1"))
    return True


async def _check_redis(request: Request) -> bool:
    pool = getattr(request.app.state, "redis", None)
    if pool is None:
        raise RuntimeError("queue not connected")
    await pool.ping()
    return True


async def _probe(request: Request, name: str, coro: Any) -> tuple[str, str]:
    try:
        await asyncio.wait_for(coro, timeout=CHECK_TIMEOUT_SEC)
    except Exception as exc:
        _log_change(request, name, "down", type(exc).__name__)
        return name, "down"
    _log_change(request, name, "ok")
    return name, "ok"


def _log_change(request: Request, name: str, state: str, error: str = "") -> None:
    """One line per transition, not one per probe."""
    seen: dict[str, str] = getattr(request.app.state, "health_seen", None) or {}
    if seen.get(name) == state:
        return
    seen[name] = state
    request.app.state.health_seen = seen
    if state == "down":
        log.warning("health_check_failed", component=name, error=error)
    else:
        log.info("health_check_recovered", component=name)


async def _components(request: Request) -> dict[str, str]:
    cached: _Cached | None = getattr(request.app.state, "health_cache", None)
    now = time.monotonic()
    if cached is not None and now - cached.at < CACHE_TTL_SEC:
        return cached.components

    components = dict(
        await asyncio.gather(
            _probe(request, "database", _check_db(request)),
            _probe(request, "redis", _check_redis(request)),
        )
    )
    request.app.state.health_cache = _Cached(at=now, components=components)
    return components


@router.get("/health/live")
async def liveness() -> dict[str, str]:
    """Is the process up? Nothing else.

    This is what the platform routes on. Reporting a broken dependency here
    would take the machine out of rotation entirely, and then Jira and Telegram
    could not even reach the endpoints that answer 503 and make them retry —
    an outage in Postgres would look like the whole app vanished.
    """
    return {"status": "alive"}


@router.get("/health")
async def health(request: Request, response: Response) -> dict[str, Any]:
    """Readiness: what actually works right now, for humans and monitoring."""
    components = await _components(request)
    healthy = all(state == "ok" for state in components.values())
    response.status_code = 200 if healthy else 503
    return {"status": "ok" if healthy else "degraded", "components": components}
