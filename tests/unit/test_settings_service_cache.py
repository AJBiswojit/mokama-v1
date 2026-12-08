"""Settings cache without a database: TTL, coalescing, invalidation, failures (D7)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.core.errors import ServiceUnavailable
from app.modules.reference import settings_service as svc
from app.modules.reference.settings_service import (
    SETTINGS_CACHE_TTL_SECONDS,
    SETTINGS_INVALIDATION_CHANNEL,
    SettingsConfigurationError,
    SettingsService,
    publish_invalidation,
)


class FakeMonotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _service(monotonic: FakeMonotonic, loader: Any) -> SettingsService:
    service = SettingsService(None, monotonic=monotonic)  # type: ignore[arg-type]
    service._read_all = loader  # type: ignore[method-assign]
    return service


def _counting_loader(values: dict[str, Any], calls: list[int], delay: float = 0.0) -> Any:
    async def _load() -> dict[str, Any]:
        calls.append(1)
        if delay:
            await asyncio.sleep(delay)
        return dict(values)

    return _load


def test_ttl_is_one_named_sixty_second_constant() -> None:
    assert SETTINGS_CACHE_TTL_SECONDS == 60.0
    assert SETTINGS_INVALIDATION_CHANNEL == "mokama:settings:invalidate"


async def test_snapshot_is_reused_until_ttl_then_reloaded() -> None:
    clock = FakeMonotonic()
    calls: list[int] = []
    service = _service(clock, _counting_loader({"REQUEST_TTL_SECONDS": 600}, calls))
    assert await service.get("REQUEST_TTL_SECONDS") == 600
    clock.now += SETTINGS_CACHE_TTL_SECONDS - 1
    assert await service.get("REQUEST_TTL_SECONDS") == 600
    assert len(calls) == 1
    clock.now += 2
    await service.get("REQUEST_TTL_SECONDS")
    assert len(calls) == 2


async def test_concurrent_refreshes_are_coalesced_into_one_query() -> None:
    clock = FakeMonotonic()
    calls: list[int] = []
    service = _service(clock, _counting_loader({"REQUEST_TTL_SECONDS": 600}, calls, delay=0.02))
    results = await asyncio.gather(*(service.get("REQUEST_TTL_SECONDS") for _ in range(25)))
    assert set(results) == {600}
    assert len(calls) == 1


async def test_invalidate_forces_a_reload_on_the_next_read() -> None:
    clock = FakeMonotonic()
    calls: list[int] = []
    values = {"REQUEST_TTL_SECONDS": 600}
    service = _service(clock, _counting_loader(values, calls))
    assert await service.get("REQUEST_TTL_SECONDS") == 600
    values["REQUEST_TTL_SECONDS"] = 900
    service.invalidate()
    assert await service.get("REQUEST_TTL_SECONDS") == 900
    assert len(calls) == 2


async def test_refresh_that_overlaps_an_invalidation_is_not_cached() -> None:
    """A load that began before an invalidation must not store its (stale) result."""
    clock = FakeMonotonic()
    release = asyncio.Event()
    state = {"value": 600}

    async def slow_loader() -> dict[str, Any]:
        snapshot = {"REQUEST_TTL_SECONDS": state["value"]}
        await release.wait()
        return snapshot

    service = _service(clock, slow_loader)
    pending = asyncio.create_task(service.get("REQUEST_TTL_SECONDS"))
    await asyncio.sleep(0)
    state["value"] = 900
    service.invalidate()
    release.set()
    assert await pending == 600  # the overlapping caller may see the value it loaded
    assert service._snapshot is None  # ...but the stale result was never cached
    assert service._expires_at == 0.0


async def test_gating_settings_always_read_the_database() -> None:
    clock = FakeMonotonic()
    fresh_reads: list[str] = []
    service = _service(clock, _counting_loader({"HOLD_BUFFER_DAYS": 5}, []))

    async def read_one(definition: Any) -> Any:
        fresh_reads.append(definition.key)
        return 7

    service._read_one = read_one  # type: ignore[method-assign]
    assert await service.get("HOLD_BUFFER_DAYS") == 7
    assert await service.get("HOLD_BUFFER_DAYS") == 7
    assert fresh_reads == ["HOLD_BUFFER_DAYS", "HOLD_BUFFER_DAYS"]


class _BrokenSessionmaker:
    """Stands in for the sessionmaker when the database is unreachable."""

    def __init__(self) -> None:
        self.failing = False

    def __call__(self) -> Any:
        if self.failing:
            raise ConnectionError("connection refused")
        return _EmptySession()


class _EmptySession:
    async def __aenter__(self) -> _EmptySession:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, _statement: object) -> Any:
        class _Result:
            def all(self) -> list[Any]:
                return [_Row("REQUEST_TTL_SECONDS", 600)]

            def first(self) -> Any:
                return _Row("REQUEST_TTL_SECONDS", 600)

        return _Result()


class _Row:
    def __init__(self, key: str, value: Any) -> None:
        self.key = key
        self.value = value


async def test_database_failure_after_expiry_raises_service_unavailable() -> None:
    clock = FakeMonotonic()
    sessions = _BrokenSessionmaker()
    service = SettingsService(sessions, monotonic=clock)  # type: ignore[arg-type]
    assert await service.get("REQUEST_TTL_SECONDS") == 600
    clock.now += SETTINGS_CACHE_TTL_SECONDS + 1
    sessions.failing = True
    with pytest.raises(ServiceUnavailable):
        await service.get("REQUEST_TTL_SECONDS")


async def test_gating_read_failure_raises_service_unavailable_not_a_stale_value() -> None:
    clock = FakeMonotonic()
    sessions = _BrokenSessionmaker()
    service = SettingsService(sessions, monotonic=clock)  # type: ignore[arg-type]
    sessions.failing = True
    with pytest.raises(ServiceUnavailable):
        await service.get("HOLD_BUFFER_DAYS")


async def test_fresh_snapshot_survives_a_database_outage_within_its_ttl() -> None:
    clock = FakeMonotonic()
    sessions = _BrokenSessionmaker()
    service = SettingsService(sessions, monotonic=clock)  # type: ignore[arg-type]
    await service.get("REQUEST_TTL_SECONDS")
    sessions.failing = True
    assert await service.get("REQUEST_TTL_SECONDS") == 600  # cache, not a 503


async def test_missing_and_invalid_stored_values_are_configuration_errors() -> None:
    clock = FakeMonotonic()
    service = _service(clock, _counting_loader({}, []))
    with pytest.raises(SettingsConfigurationError):
        await service.get("REQUEST_TTL_SECONDS")
    service2 = _service(clock, _counting_loader({"REQUEST_TTL_SECONDS": "600"}, []))
    with pytest.raises(SettingsConfigurationError):
        await service2.get("REQUEST_TTL_SECONDS")


async def test_unknown_and_derived_keys_are_refused() -> None:
    service = _service(FakeMonotonic(), _counting_loader({}, []))
    with pytest.raises(SettingsConfigurationError):
        await service.get("NOT_A_REGISTERED_KEY")
    with pytest.raises(SettingsConfigurationError):
        await service.get("REQUIRE_PAYOUT_BEFORE_ACCEPT")


async def test_public_config_contains_only_allowlisted_keys() -> None:
    from app.modules.reference.settings_registry import BY_KEY, PUBLIC_KEYS

    values = {key: BY_KEY[key].default for key in BY_KEY if BY_KEY[key].seeded}
    service = _service(FakeMonotonic(), _counting_loader(values, []))

    async def read_one(definition: Any) -> Any:
        return values[definition.key]

    service._read_one = read_one  # type: ignore[method-assign]
    config = await service.public_config()
    assert set(config) == set(PUBLIC_KEYS)


class _FakePubSub:
    def __init__(self, script: list[Any]) -> None:
        self._script = script
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribed = channel

    async def listen(self) -> Any:
        for item in self._script:
            if isinstance(item, Exception):
                raise item
            yield item
        await asyncio.Event().wait()  # idle until cancelled

    async def aclose(self) -> None:
        self.closed = True


class _FakeRedis:
    def __init__(self, sessions: list[list[Any]]) -> None:
        self._sessions = sessions
        self.pubsubs: list[_FakePubSub] = []
        self.published: list[tuple[str, str]] = []

    def pubsub(self, **_: Any) -> _FakePubSub:
        script = self._sessions.pop(0) if self._sessions else []
        pubsub = _FakePubSub(script)
        self.pubsubs.append(pubsub)
        return pubsub

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


async def test_listener_invalidates_on_message_and_reconnects_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(svc, "_RECONNECT_MIN_SECONDS", 0.0)
    redis_client = _FakeRedis(
        [
            [{"type": "message", "data": "invalidate"}, ConnectionError("dropped")],
            [{"type": "message", "data": "invalidate"}],
        ]
    )
    service = _service(FakeMonotonic(), _counting_loader({}, []))
    invalidations: list[int] = []
    original = service.invalidate

    def counting_invalidate() -> None:
        invalidations.append(1)
        original()

    service.invalidate = counting_invalidate  # type: ignore[method-assign]
    task = asyncio.create_task(service.run_invalidation_listener(redis_client))  # type: ignore[arg-type]
    for _ in range(200):
        await asyncio.sleep(0.005)
        if len(redis_client.pubsubs) >= 2 and len(invalidations) >= 4:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(redis_client.pubsubs) >= 2, "listener must reconnect after a failure"
    assert len(invalidations) >= 4, "subscribe and messages must each invalidate"
    assert all(p.closed for p in redis_client.pubsubs), "pubsub handles must be closed"


async def test_publish_is_best_effort_and_reports_failure() -> None:
    class Broken:
        async def publish(self, channel: str, message: str) -> int:
            raise ConnectionError("redis down")

    assert await publish_invalidation(Broken()) is False  # type: ignore[arg-type]
    good = _FakeRedis([])
    assert await publish_invalidation(good) is True  # type: ignore[arg-type]
    assert good.published == [(SETTINGS_INVALIDATION_CHANNEL, "invalidate")]
