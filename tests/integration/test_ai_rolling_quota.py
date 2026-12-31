# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Rolling 60-minute quotas for TTS and AI feedback (owner decision, Prompt 19 Batch 19A).

Real Redis, injected clock values only. No test waits for wall-clock time.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.modules.ai import quota
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.pricing import IST
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from tests.integration.ai_consent_support import quota_redis  # noqa: F401

pytestmark = pytest.mark.integration

POLICY = quota.TTS_HOURLY
START = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)


def _charge(client: Redis, account: uuid.UUID, op: str, now: dt.datetime) -> Any:
    return quota.charge(client, policy=POLICY, account=account, op=op, now=now)


async def _fill(
    client: Redis, account: uuid.UUID, now: dt.datetime, count: int, prefix: str = "fill"
) -> list[Any]:
    charges = []
    for index in range(count):
        charges.append(await _charge(client, account, f"{prefix}-{index}", now))
    return charges


def test_policy_is_a_rolling_hour_of_sixty() -> None:
    assert quota.TTS_HOURLY.window == "rolling_hour"
    assert quota.TTS_HOURLY.limit == 60
    assert quota.AI_FEEDBACK_HOURLY.window == "rolling_hour"
    assert quota.AI_FEEDBACK_HOURLY.limit == 60


async def test_exactly_sixty_permitted_and_the_sixty_first_is_refused(
    quota_redis: Redis,
) -> None:
    account = uuid.uuid4()
    charges = await _fill(quota_redis, account, START, 60)
    assert all(c.outcome == "charged" for c in charges)
    with pytest.raises(quota.AIRateLimitedError) as refused:
        await _charge(quota_redis, account, "sixty-first", START)
    assert refused.value.code == "AI_RATE_LIMITED"
    assert refused.value.http_status == 429


async def test_retry_after_is_the_exact_wait_until_the_oldest_charge_leaves(
    quota_redis: Redis,
) -> None:
    account = uuid.uuid4()
    await _fill(quota_redis, account, START, 60)
    later = START + dt.timedelta(seconds=100)
    with pytest.raises(quota.AIRateLimitedError) as refused:
        await _charge(quota_redis, account, "late", later)
    # The oldest charge was at START; it leaves at START + 3600 s, so 3500 s remain at +100 s.
    assert refused.value.headers["Retry-After"] == "3500"
    assert refused.value.details["retry_after_seconds"] == 3500


async def test_midnight_does_not_reset_a_rolling_hour(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    late = dt.datetime(2026, 12, 29, 23, 30, tzinfo=IST)
    await _fill(quota_redis, account, late, 60)
    just_after_midnight = dt.datetime(2026, 12, 30, 0, 10, tzinfo=IST)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "after-midnight", just_after_midnight)


async def test_fixed_clock_hour_boundary_does_not_double_the_allowance(
    quota_redis: Redis,
) -> None:
    account = uuid.uuid4()
    await _fill(quota_redis, account, dt.datetime(2026, 12, 29, 10, 59, 59, tzinfo=IST), 60)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(
            quota_redis, account, "top-of-hour", dt.datetime(2026, 12, 29, 11, 0, tzinfo=IST)
        )


async def test_capacity_returns_exactly_when_the_oldest_charge_leaves(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    # Staggered charges: one per second, so capacity returns one slot per second, not in a burst.
    for index in range(60):
        await _charge(quota_redis, account, f"stagger-{index}", START + dt.timedelta(seconds=index))
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "still-full", START + dt.timedelta(seconds=59))
    # At START + 3600 s exactly the charge made at START has left, so one slot is free.
    freed = await _charge(quota_redis, account, "one-slot", START + dt.timedelta(seconds=3600))
    assert freed.outcome == "charged"
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "no-second-slot", START + dt.timedelta(seconds=3600))
    # The next slot returns one second later, when the charge made at START + 1 s has left.
    next_slot = await _charge(quota_redis, account, "next-slot", START + dt.timedelta(seconds=3601))
    assert next_slot.outcome == "charged"


async def test_a_burst_frees_all_its_slots_together(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    await _fill(quota_redis, account, START, 60)
    # All 60 charges share one timestamp, so all 60 slots return at the same instant.
    at_expiry = START + dt.timedelta(seconds=3600)
    refilled = await _fill(quota_redis, account, at_expiry, 60, prefix="refill")
    assert all(c.outcome == "charged" for c in refilled)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "sixty-first-again", at_expiry)


async def test_concurrent_requests_cannot_exceed_the_allowance(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    results = await asyncio.gather(
        *(_charge_or_refusal(quota_redis, account, f"race-{i}", START) for i in range(80)),
        return_exceptions=False,
    )
    charged = [r for r in results if r == "charged"]
    refused = [r for r in results if r == "refused"]
    assert len(charged) == 60
    assert len(refused) == 20


async def _charge_or_refusal(client: Redis, account: uuid.UUID, op: str, now: dt.datetime) -> str:
    try:
        await _charge(client, account, op, now)
    except quota.AIRateLimitedError:
        return "refused"
    return "charged"


async def test_replay_of_the_same_operation_never_consumes_another_unit(
    quota_redis: Redis,
) -> None:
    account = uuid.uuid4()
    first = await _charge(quota_redis, account, "same-op", START)
    replay = await _charge(quota_redis, account, "same-op", START + dt.timedelta(seconds=5))
    assert first.outcome == "charged"
    assert replay.outcome == "replayed"
    # 59 more distinct operations still fit: the replay consumed nothing.
    await _fill(quota_redis, account, START + dt.timedelta(seconds=6), 59)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "sixty-first-distinct", START + dt.timedelta(seconds=7))


async def test_refund_removes_only_its_own_charge(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    mine = await _charge(quota_redis, account, "mine", START)
    other = await _charge(quota_redis, account, "other", START)
    await quota.refund(quota_redis, mine)
    # One slot is free; the other request's charge is still counted.
    await _fill(quota_redis, account, START, 59)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "one-too-many", START)
    assert other.outcome == "charged"


async def test_stale_refund_cannot_release_a_newer_charge(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    original = await _charge(quota_redis, account, "shared-op", START)
    await quota.refund(quota_redis, original)
    newer = await _charge(quota_redis, account, "shared-op", START)
    assert newer.outcome == "charged"
    # A second refund with the stale token must not remove the newer charge.
    await quota.refund(quota_redis, original)
    await _fill(quota_redis, account, START, 59)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, account, "over", START)


async def test_accounts_are_isolated_and_the_key_ignores_sessions_and_roles(
    quota_redis: Redis,
) -> None:
    account, neighbour = uuid.uuid4(), uuid.uuid4()
    await _fill(quota_redis, account, START, 60)
    # Another account is unaffected.
    other = await _charge(quota_redis, neighbour, "neighbour-op", START)
    assert other.outcome == "charged"
    # The same account under any role or session uses the same key, because the key is derived from
    # the account identifier alone.
    counter_a, _ = quota.keys_for(POLICY, account=account, op="x", now=START)
    counter_b, _ = quota.keys_for(POLICY, account=account, op="y", now=START + dt.timedelta(days=1))
    assert counter_a == counter_b


class _UnavailableRedis:
    def register_script(self, _script: str) -> Any:
        async def _fail(**_kwargs: Any) -> Any:
            raise RedisConnectionError("redis unavailable")

        return _fail


async def test_redis_unavailable_fails_closed_for_rolling_quotas() -> None:
    with pytest.raises(AIUnavailableError) as failed:
        await quota.charge(
            _UnavailableRedis(),
            policy=quota.AI_FEEDBACK_HOURLY,
            account=uuid.uuid4(),
            op="op",
            now=START,
        )
    assert failed.value.details == {"reason": "quota_store_unavailable"}
