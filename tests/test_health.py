from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import httpx

from app.config import Settings
from app.main import create_app


class _FakeSession:
    def __init__(self, fail: bool) -> None:
        self._fail = fail

    async def execute(self, _stmt: Any) -> None:
        if self._fail:
            raise RuntimeError("db down")


def _session_factory(fail: bool = False) -> Any:
    @asynccontextmanager
    async def factory_cm() -> Any:
        yield _FakeSession(fail)

    class _Factory:
        def __call__(self) -> Any:
            return factory_cm()

    return _Factory()


class _FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self._fail = fail

    async def ping(self) -> bool:
        if self._fail:
            raise RuntimeError("redis down")
        return True


def _client(settings: Settings, *, db_fail: bool = False, redis_fail: bool = False) -> Any:
    app = create_app(settings)
    app.state.session_factory = _session_factory(db_fail)
    app.state.redis = _FakeRedis(redis_fail)
    # ASGITransport skips lifespan, so the stubbed state above stays in place.
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_health_ok(settings: Settings) -> None:
    async with _client(settings) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "components": {"database": "ok", "redis": "ok"},
    }


async def test_health_reports_degraded_when_redis_is_down(settings: Settings) -> None:
    async with _client(settings, redis_fail=True) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json()["components"] == {"database": "ok", "redis": "down"}


async def test_health_reports_degraded_when_db_is_down(settings: Settings) -> None:
    async with _client(settings, db_fail=True) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json()["components"]["database"] == "down"
