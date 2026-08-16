"""Liveness/readiness endpoint: verifies Postgres and Redis are reachable."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request, Response
from sqlalchemy import text

from app.logging_setup import get_logger

router = APIRouter(tags=["ops"])
log = get_logger(__name__)

_CHECK_TIMEOUT = 3.0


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


async def _safe(name: str, coro: Any) -> tuple[str, str]:
    try:
        await asyncio.wait_for(coro, timeout=_CHECK_TIMEOUT)
    except Exception as exc:
        log.warning("health_check_failed", component=name, error=type(exc).__name__)
        return name, "down"
    return name, "ok"


@router.get("/health")
async def health(request: Request, response: Response) -> dict[str, Any]:
    results = dict(
        await asyncio.gather(
            _safe("database", _check_db(request)),
            _safe("redis", _check_redis(request)),
        )
    )
    healthy = all(v == "ok" for v in results.values())
    response.status_code = 200 if healthy else 503
    return {"status": "ok" if healthy else "degraded", "components": results}
