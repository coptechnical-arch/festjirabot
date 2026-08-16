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
    async def factory_cm(factory: Any) -> Any:
        factory.opened += 1
        yield _FakeSession(fail)

    class _Factory:
        opened = 0

        def __call__(self) -> Any:
            return factory_cm(self)

    return _Factory()


class _FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self._fail = fail

    async def ping(self) -> bool:
        if self._fail:
            raise RuntimeError("redis down")
        return True


def _client_for(app: Any) -> httpx.AsyncClient:
    """A client bound to an app the test assembled itself."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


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


async def test_repeated_probes_do_not_repeat_the_work(settings: Settings) -> None:
    """An unhealthy machine is probed constantly; each probe must not connect."""
    factory = _session_factory()
    app = create_app(settings)
    app.state.session_factory = factory
    app.state.redis = _FakeRedis()

    async with _client_for(app) as client:
        for _ in range(20):
            assert (await client.get("/health")).status_code == 200

    assert factory.opened == 1


async def test_a_failing_check_is_logged_once_not_once_per_probe(
    settings: Settings, caplog: Any
) -> None:
    import logging

    app = create_app(settings)
    app.state.session_factory = _session_factory(fail=True)
    app.state.redis = _FakeRedis()

    with caplog.at_level(logging.WARNING):
        async with _client_for(app) as client:
            for _ in range(5):
                assert (await client.get("/health")).status_code == 503

    failures = [record for record in caplog.records if "health_check_failed" in record.getMessage()]
    assert len(failures) <= 1


async def test_a_stale_verdict_expires(settings: Settings, monkeypatch: Any) -> None:
    from app.api import health as health_module

    monkeypatch.setattr(health_module, "CACHE_TTL_SEC", 0.0)
    factory = _session_factory()
    app = create_app(settings)
    app.state.session_factory = factory
    app.state.redis = _FakeRedis()

    async with _client_for(app) as client:
        await client.get("/health")
        await client.get("/health")

    assert factory.opened == 2


async def test_liveness_stays_green_while_dependencies_are_down(settings: Settings) -> None:
    """Routing follows this: an unroutable machine cannot even answer 503."""
    app = create_app(settings)
    app.state.session_factory = _session_factory(fail=True)
    app.state.redis = _FakeRedis(fail=True)

    async with _client_for(app) as client:
        live = await client.get("/health/live")
        ready = await client.get("/health")

    assert live.status_code == 200
    assert live.json() == {"status": "alive"}
    # And the full picture is still available for whoever asks for it.
    assert ready.status_code == 503
    assert ready.json()["components"] == {"database": "down", "redis": "down"}


async def test_liveness_does_not_touch_the_database(settings: Settings) -> None:
    factory = _session_factory()
    app = create_app(settings)
    app.state.session_factory = factory
    app.state.redis = _FakeRedis()

    async with _client_for(app) as client:
        await client.get("/health/live")

    assert factory.opened == 0
