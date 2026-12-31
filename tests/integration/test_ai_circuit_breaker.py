# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Redis-backed provider circuit breaker. Real Redis; injected clock values only.

Each test uses a unique provider name, so no key is shared between tests.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Awaitable, Callable

import pytest
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.circuit import BreakerPolicy, CircuitBreaker, Probe
from app.modules.ai.pricing import IST
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from tests.integration.ai_consent_support import quota_redis  # noqa: F401

pytestmark = pytest.mark.integration

T0 = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
POLICY = BreakerPolicy(failure_threshold=3, cooldown_ms=60_000, probe_lease_ms=30_000)


def _breaker(client: Redis) -> CircuitBreaker:
    return CircuitBreaker(
        client, provider=f"sarvam-test-{uuid.uuid4().hex}", feature="stt", policy=POLICY
    )


def _at(seconds: float) -> dt.datetime:
    return T0 + dt.timedelta(seconds=seconds)


async def _trip(breaker: CircuitBreaker, start: float = 0.0) -> None:
    for index in range(POLICY.failure_threshold):
        probe = await breaker.allow(_at(start + index))
        assert probe.kind == "closed"
        await breaker.record(probe, success=False, now=_at(start + index))


async def test_closed_admits_and_failures_below_threshold_do_not_open(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    for index in range(POLICY.failure_threshold - 1):
        probe = await breaker.allow(_at(index))
        await breaker.record(probe, success=False, now=_at(index))
    assert (await breaker.allow(_at(10))).kind == "closed"


async def test_a_success_resets_the_failure_count(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    for index in range(POLICY.failure_threshold - 1):
        await breaker.record(await breaker.allow(_at(index)), success=False, now=_at(index))
    await breaker.record(await breaker.allow(_at(5)), success=True, now=_at(5))
    for index in range(POLICY.failure_threshold - 1):
        await breaker.record(await breaker.allow(_at(6 + index)), success=False, now=_at(6 + index))
    assert (await breaker.allow(_at(20))).kind == "closed"


async def test_threshold_opens_the_circuit_and_refuses_with_a_stable_reason(
    quota_redis: Redis,
) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    with pytest.raises(AIUnavailableError) as refused:
        await breaker.allow(_at(10))
    assert refused.value.details == {"reason": "circuit_open"}


async def test_open_circuit_ignores_late_results(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    stale = Probe(kind="closed", token="")
    await _trip(breaker)
    # A closed-admission result that lands while the circuit is open is ignored.
    assert await breaker.record(stale, success=True, now=_at(12)) is False
    with pytest.raises(AIUnavailableError):
        await breaker.allow(_at(12))  # still open: the late success did not close it


async def test_exactly_one_recovery_probe_is_admitted_after_cooldown(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    recovery = _at(POLICY.cooldown_ms / 1000 + 2)
    probes = await asyncio.gather(
        *(breaker.allow(recovery) for _ in range(20)), return_exceptions=True
    )
    admitted = [p for p in probes if isinstance(p, Probe)]
    refused = [p for p in probes if isinstance(p, AIUnavailableError)]
    assert len(admitted) == 1
    assert admitted[0].kind == "probe"
    assert len(refused) == 19


async def test_not_admitted_before_the_cooldown_ends(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    with pytest.raises(AIUnavailableError):
        await breaker.allow(_at(POLICY.cooldown_ms / 1000 - 1))


async def test_successful_probe_closes_the_circuit(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    recovery = _at(70)
    probe = await breaker.allow(recovery)
    assert await breaker.record(probe, success=True, now=_at(71)) is True
    assert (await breaker.allow(_at(72))).kind == "closed"


async def test_failed_probe_reopens_and_restarts_the_cooldown(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    probe = await breaker.allow(_at(70))
    assert await breaker.record(probe, success=False, now=_at(71)) is True
    with pytest.raises(AIUnavailableError):
        await breaker.allow(_at(100))  # the cooldown restarted at 71 s
    assert (await breaker.allow(_at(131))).kind == "probe"


async def test_stale_probe_cannot_close_a_newer_probe(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    first = await breaker.allow(_at(70))
    # The first probe's lease expires without a result; a second probe takes over.
    second = await breaker.allow(_at(70 + POLICY.probe_lease_ms / 1000 + 1))
    assert second.kind == "probe"
    assert second.token != first.token
    # The stale first probe reports success late. It must be ignored.
    assert await breaker.record(first, success=True, now=_at(105)) is False
    with pytest.raises(AIUnavailableError):
        await breaker.allow(_at(106))  # still half-open with the second probe in flight
    assert await breaker.record(second, success=True, now=_at(107)) is True
    assert (await breaker.allow(_at(108))).kind == "closed"


async def test_stale_probe_cannot_reopen_a_newer_successful_probe(quota_redis: Redis) -> None:
    breaker = _breaker(quota_redis)
    await _trip(breaker)
    first = await breaker.allow(_at(70))
    second = await breaker.allow(_at(70 + POLICY.probe_lease_ms / 1000 + 1))
    assert await breaker.record(second, success=True, now=_at(105)) is True
    assert await breaker.record(first, success=False, now=_at(106)) is False
    assert (await breaker.allow(_at(107))).kind == "closed"


async def test_unavailable_redis_fails_closed_for_admission(test_settings: object) -> None:
    class _Down:
        def register_script(self, _script: str) -> Callable[..., Awaitable[object]]:
            async def _fail(**_kwargs: object) -> object:
                raise RedisConnectionError("redis unavailable")

            return _fail

    breaker = CircuitBreaker(_Down(), provider="sarvam-down", feature="stt", policy=POLICY)
    with pytest.raises(AIUnavailableError) as refused:
        await breaker.allow(T0)
    assert refused.value.details == {"reason": "circuit_store_unavailable"}


async def test_unavailable_redis_result_recording_never_raises(test_settings: object) -> None:
    class _Down:
        def register_script(self, _script: str) -> Callable[..., Awaitable[object]]:
            async def _fail(**_kwargs: object) -> object:
                raise RedisConnectionError("redis unavailable")

            return _fail

    breaker = CircuitBreaker(_Down(), provider="sarvam-down", feature="stt", policy=POLICY)
    assert await breaker.record(Probe(kind="closed", token=""), success=False, now=T0) is False
