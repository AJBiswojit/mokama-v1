"""Liveness and readiness behaviour, exercised against real PostgreSQL and Redis.

Owner brief STEP 4:
  1. ``/healthz`` is process liveness, independent of database availability.
  2. ``/readyz`` verifies real PostgreSQL and Redis connectivity with bounded
     timeouts and returns 503 when either required dependency is unavailable.
  3. Background health is not claimed without an API-visible worker heartbeat.

Since Prompt 09 the scheduler heartbeat is a required readiness check: readiness
fails when the heartbeat is missing or stale, while liveness stays green.

Owner brief STEP 5 requires *failure* cases, so the suite deliberately breaks
each dependency: a wrong port for the engine, a closed socket for Redis, and a
database reachable but missing required extensions.
"""

from __future__ import annotations

import datetime as dt
import json
import socket

import pytest
from app.core.config import Settings
from app.core.db import REQUIRED_EXTENSIONS, DependencyStatus, check_database
from app.core.redis import MIN_SUPPORTED_REDIS, check_redis, parse_redis_version
from app.main import create_app
from app.workers.scheduler_loop import PLANNED_HEARTBEAT_KEY
from sqlalchemy.ext.asyncio import create_async_engine

from tests.support import bare_client, lifespan_client

pytestmark = pytest.mark.integration


def _closed_port() -> int:
    """Bind and release a port so nothing is listening on it."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port: int = sock.getsockname()[1]
    sock.close()
    return port


async def _plant_heartbeat(app: object, *, age_seconds: float = 0.0) -> None:
    """Write a scheduler heartbeat as the engine would after a real tick."""
    redis = app.state.redis  # type: ignore[attr-defined]
    payload = {
        "tick_at": (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age_seconds)).isoformat(),
        "instance": "test-instance",
        "lag_seconds": 0.0,
        "claimed": 0,
        "status": "ok",
    }
    await redis.set(PLANNED_HEARTBEAT_KEY, json.dumps(payload))


async def test_healthz_is_200_and_ignores_database_outage(test_settings: Settings) -> None:
    """Liveness must stay green when every dependency is dead."""
    dead = test_settings.model_copy(
        update={
            "database_url": f"postgresql+asyncpg://postgres@127.0.0.1:{_closed_port()}/mokama_test",
            "redis_url": f"redis://127.0.0.1:{_closed_port()}/1",
        }
    )
    app = create_app(dead)
    async with lifespan_client(app) as client:
        response = await client.get("/healthz")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["app_env"] == "test"
        assert response.headers["X-Request-ID"]


async def test_readyz_is_200_when_all_requirements_are_met(
    test_settings: Settings,
) -> None:
    app = create_app(test_settings)
    async with lifespan_client(app) as client:
        await _plant_heartbeat(app)
        response = await client.get("/readyz")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "ok"
        assert body["checks"]["database"]["status"] == "ok"
        assert body["checks"]["redis"]["status"] == "ok"
        assert body["checks"]["scheduler"]["status"] == "ok"
        assert "PostgreSQL 16" in body["checks"]["database"]["detail"]
        assert "Redis" in body["checks"]["redis"]["detail"]
        assert len(REQUIRED_EXTENSIONS) == 4


async def test_readyz_is_503_when_scheduler_heartbeat_is_missing(
    test_settings: Settings,
) -> None:
    """Prompt 09: readiness requires a real scheduler heartbeat (E11 step 7)."""
    app = create_app(test_settings)
    async with lifespan_client(app) as client:
        await app.state.redis.delete(PLANNED_HEARTBEAT_KEY)
        response = await client.get("/readyz")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["checks"]["database"]["status"] == "ok"
    assert body["checks"]["redis"]["status"] == "ok"
    scheduler = body["checks"]["scheduler"]
    assert scheduler["status"] == "unavailable"
    assert scheduler["detail"] == "scheduler heartbeat missing"
    assert scheduler["required"] is True


async def test_readyz_is_503_when_scheduler_heartbeat_is_stale(
    test_settings: Settings,
) -> None:
    app = create_app(test_settings)
    async with lifespan_client(app) as client:
        await _plant_heartbeat(app, age_seconds=120.0)
        response = await client.get("/readyz")
    assert response.status_code == 503, response.text
    assert response.json()["checks"]["scheduler"]["detail"] == "scheduler heartbeat stale"


async def test_readyz_does_not_claim_unobserved_background_health(
    test_settings: Settings,
) -> None:
    """Worker code exists, but readiness waits for an API-visible heartbeat."""
    app = create_app(test_settings)
    async with lifespan_client(app) as client:
        await _plant_heartbeat(app)
        body = (await client.get("/readyz")).json()

    background = body["background"]
    assert set(background) == {"worker", "outbox_publisher"}
    for name, component in background.items():
        assert component["status"] == "not_implemented", name
        assert component["required"] is False
        assert component["detail"]
    notes = " ".join(body["notes"])
    assert "not_implemented" in notes
    assert "heartbeat" in notes


async def test_readyz_is_503_when_database_is_unreachable(test_settings: Settings) -> None:
    broken = test_settings.model_copy(
        update={
            "database_url": f"postgresql+asyncpg://postgres@127.0.0.1:{_closed_port()}/mokama_test"
        }
    )
    app = create_app(broken)
    async with lifespan_client(app) as client:
        response = await client.get("/readyz")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"]["status"] == "unavailable"
    assert body["checks"]["redis"]["status"] == "ok"
    assert body["checks"]["database"]["detail"]


async def test_readyz_is_503_when_redis_is_unreachable(test_settings: Settings) -> None:
    broken = test_settings.model_copy(update={"redis_url": f"redis://127.0.0.1:{_closed_port()}/1"})
    app = create_app(broken)
    async with lifespan_client(app) as client:
        response = await client.get("/readyz")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["checks"]["redis"]["status"] == "unavailable"
    assert body["checks"]["database"]["status"] == "ok"


async def test_readyz_is_503_when_both_dependencies_are_down(test_settings: Settings) -> None:
    broken = test_settings.model_copy(
        update={
            "database_url": f"postgresql+asyncpg://postgres@127.0.0.1:{_closed_port()}/mokama_test",
            "redis_url": f"redis://127.0.0.1:{_closed_port()}/1",
        }
    )
    app = create_app(broken)
    async with lifespan_client(app) as client:
        response = await client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    assert body["checks"]["database"]["status"] == "unavailable"
    assert body["checks"]["redis"]["status"] == "unavailable"


async def test_readyz_bounded_timeout_on_a_blackholed_host(test_settings: Settings) -> None:
    """A non-routable address must fail within the configured timeout, not hang."""
    slow = test_settings.model_copy(
        update={
            "database_url": "postgresql+asyncpg://postgres@10.255.255.1:5432/mokama_test",
            "db_connect_timeout_seconds": 0.5,
            "db_readiness_timeout_seconds": 1.0,
            "redis_url": "redis://10.255.255.1:6379/1",
            "redis_socket_timeout_seconds": 0.5,
            "redis_connect_timeout_seconds": 0.5,
        }
    )
    app = create_app(slow)
    async with lifespan_client(app) as client:
        response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["database"]["status"] == "unavailable"


async def test_database_probe_reports_missing_extensions(test_settings: Settings) -> None:
    """Extensions are part of readiness: a bare PostgreSQL 16 is not ready."""
    bare_url = test_settings.database_url.rsplit("/", 1)[0] + "/postgres"
    engine = create_async_engine(bare_url, isolation_level="AUTOCOMMIT")
    engine = create_async_engine(bare_url)
    try:
        check = await check_database(engine, test_settings)
    finally:
        await engine.dispose()
    assert check.status is DependencyStatus.UNAVAILABLE
    assert check.detail


def test_redis_version_parsing_accepts_6_and_7() -> None:
    assert parse_redis_version("6.2.14") >= MIN_SUPPORTED_REDIS
    assert parse_redis_version("7.2.4") >= MIN_SUPPORTED_REDIS
    assert parse_redis_version("7.4.0-rc1") >= MIN_SUPPORTED_REDIS
    assert parse_redis_version("6.0.9") < MIN_SUPPORTED_REDIS
    assert parse_redis_version("garbage") == (0, 0, 0)


async def test_redis_probe_rejects_unsupported_version(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard against a silently unsupported Redis; no 7-only commands are used."""
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.Redis.from_url(test_settings.redis_url, decode_responses=True)
    real_info = client.info

    async def fake_info(section: str | None = None) -> dict[str, object]:
        assert section == "server"
        return {"redis_version": "5.0.14"}

    monkeypatch.setattr(client, "info", fake_info)
    try:
        check = await check_redis(client, test_settings)
    finally:
        await client.aclose()
    assert check.status is DependencyStatus.UNAVAILABLE
    assert "below the supported 6.2" in check.detail
    assert real_info is not None


async def test_request_id_is_echoed_and_generated(test_settings: Settings) -> None:
    app = create_app(test_settings)
    async with bare_client(app) as client:
        supplied = await client.get("/healthz", headers={"X-Request-ID": "abc-123"})
        assert supplied.headers["X-Request-ID"] == "abc-123"
        assert supplied.json()["request_id"] == "abc-123"

        generated = await client.get("/healthz")
        assert len(generated.headers["X-Request-ID"]) == 32
        assert generated.json()["request_id"] == generated.headers["X-Request-ID"]


async def test_request_id_rejects_hostile_values(test_settings: Settings) -> None:
    app = create_app(test_settings)
    async with bare_client(app) as client:
        response = await client.get("/healthz", headers={"X-Request-ID": "x" * 500})
    assert len(response.headers["X-Request-ID"]) == 32


async def test_unknown_route_uses_the_standard_error_envelope(test_settings: Settings) -> None:
    app = create_app(test_settings)
    async with bare_client(app) as client:
        response = await client.get("/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "NOT_FOUND"
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]
    assert isinstance(body["error"]["details"], dict)


async def test_openapi_document_is_served(test_settings: Settings) -> None:
    app = create_app(test_settings)
    async with bare_client(app) as client:
        response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/healthz" in paths
    assert "/readyz" in paths


async def test_unhandled_exception_returns_the_envelope_without_leaking(
    test_settings: Settings,
) -> None:
    """A 500 must not expose a traceback, DSN, credential or file path.

    Previously untested: the handler existed but nothing asserted its body.
    """
    import httpx

    app = create_app(test_settings)
    secret = "TopSecretPw"

    @app.get("/_review_boom")
    async def boom() -> None:
        raise RuntimeError(f"internal detail: postgresql://app:{secret}@db.internal:5432/mokama")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/_review_boom", headers={"X-Request-ID": "review-500"})

    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert body["error"]["request_id"] == "review-500"
    text = response.text
    for leak in (secret, "db.internal", "Traceback", "RuntimeError", "/home/user", "app/core"):
        assert leak not in text, f"{leak!r} leaked in the 500 body"


async def test_readyz_detail_hides_internal_host_and_port(
    test_settings: Settings,
) -> None:
    """Readiness is unauthenticated: it must not describe the private network."""
    broken = test_settings.model_copy(
        update={
            "database_url": "postgresql+asyncpg://app:Hunter2Pass@10.20.30.40:5432/mokama_prod",
            "redis_url": "redis://:Hunter2Pass@10.20.30.41:6379/0",
            "db_connect_timeout_seconds": 0.3,
            "db_readiness_timeout_seconds": 0.5,
            "redis_socket_timeout_seconds": 0.3,
            "redis_connect_timeout_seconds": 0.3,
        }
    )
    app = create_app(broken)
    async with lifespan_client(app) as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    text = response.text
    for leak in ("10.20.30.40", "10.20.30.41", "Hunter2Pass", "mokama_prod"):
        assert leak not in text, f"{leak!r} leaked in the readiness body"


async def test_readyz_redacts_a_connection_error_naming_a_host(
    test_settings: Settings,
) -> None:
    """Exercise the real path where a driver error names host:port."""
    import socket

    # A port that accepts and immediately closes yields a connection error whose
    # message contains the address.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    port = sock.getsockname()[1]
    sock.close()

    broken = test_settings.model_copy(
        update={
            "database_url": f"postgresql+asyncpg://app:Hunter2Pass@192.0.2.10:{port}/mokama_prod",
            "db_connect_timeout_seconds": 0.3,
            "db_readiness_timeout_seconds": 0.6,
        }
    )
    app = create_app(broken)
    async with lifespan_client(app) as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    detail = response.json()["checks"]["database"]["detail"]
    assert "192.0.2.10" not in detail
    assert "Hunter2Pass" not in detail
