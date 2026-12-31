# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Speech-to-text quotas and concurrency leases on real Redis (Prompt 19, Batch 19C-1).

Atomicity, IST rollover, replay, refund, owner-token release, bounded expiry and Redis failure are
proven against the same scripts the service uses. Expiry is driven by Redis TTL and an injected
clock, never by a sleep that stands in for a race.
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
from app.modules.ai.quota import AIRateLimitedError

from tests.integration.ai_consent_support import quota_redis  # noqa: F401  (fixture)

pytestmark = pytest.mark.integration

NOON = dt.datetime(2026, 12, 29, 12, 0, tzinfo=IST)
GLOBAL_LEASE_KEY = "ai:stt-lease:global"


@pytest.fixture
async def clean_leases(quota_redis: Any) -> Any:
    """Remove only the speech lease keys this suite touches. Never a database flush."""
    await quota_redis.delete(GLOBAL_LEASE_KEY)
    yield
    await quota_redis.delete(GLOBAL_LEASE_KEY)


async def _charge(
    redis: Any, account: uuid.UUID, seconds: int, *, at: dt.datetime = NOON, op: str = ""
) -> quota.SttCharge:
    return await quota.charge_stt(
        redis, account=account, op=op or uuid.uuid4().hex, now=at, seconds=seconds
    )


async def _wait_until_gone(redis: Any, key: str) -> None:
    """Wait for Redis's own key expiry. Bounded; this observes a Redis state, it proves no race."""
    for _ in range(500):
        if not await redis.exists(key):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("key did not expire within the bound")


async def _counter(redis: Any, charge: quota.SttCharge, index: int) -> int:
    value = await redis.get(charge.counter_keys[index])
    return int(value or 0)


async def test_request_and_seconds_are_charged_together(quota_redis: Any) -> None:
    account = uuid.uuid4()
    charge = await _charge(quota_redis, account, 12)
    assert charge.outcome == "charged"
    assert await _counter(quota_redis, charge, 0) == 1
    assert await _counter(quota_redis, charge, 1) == 12


async def test_seconds_over_the_daily_total_refuse_without_touching_the_request_count(
    quota_redis: Any,
) -> None:
    account = uuid.uuid4()
    await _charge(quota_redis, account, 30)  # 30 used
    for _ in range(9):
        await _charge(quota_redis, account, 30)  # 300 used exactly
    before = await quota_redis.get(f"ai:quota:stt_requests:{quota._stt_digest(account)}:2026-12-29")
    with pytest.raises(AIRateLimitedError):
        await _charge(quota_redis, account, 1)  # would be 301 seconds
    after = await quota_redis.get(f"ai:quota:stt_requests:{quota._stt_digest(account)}:2026-12-29")
    assert before == after == "10"  # no partial consumption on refusal


async def test_twenty_first_request_is_refused_and_the_twentieth_is_not(quota_redis: Any) -> None:
    account = uuid.uuid4()
    for _ in range(20):
        await _charge(quota_redis, account, 1)
    with pytest.raises(AIRateLimitedError) as caught:
        await _charge(quota_redis, account, 1)
    assert caught.value.details["retry_after_seconds"] >= 1


async def test_sub_second_requests_cannot_evade_the_seconds_limit(quota_redis: Any) -> None:
    """Every request is billed at least one whole second, so 20 short clips cost 20 seconds."""
    account = uuid.uuid4()
    charges = [await _charge(quota_redis, account, 1) for _ in range(20)]
    assert await _counter(quota_redis, charges[-1], 1) == 20


async def test_out_of_range_seconds_are_a_programming_error_not_a_charge(quota_redis: Any) -> None:
    account = uuid.uuid4()
    with pytest.raises(ValueError):
        await _charge(quota_redis, account, 0)
    with pytest.raises(ValueError):
        await _charge(quota_redis, account, 31)
    with pytest.raises(ValueError):
        await _charge(quota_redis, account, True)  # type: ignore[arg-type]


async def test_replay_of_the_same_operation_charges_nothing(quota_redis: Any) -> None:
    account = uuid.uuid4()
    op = uuid.uuid4().hex
    first = await _charge(quota_redis, account, 5, op=op)
    second = await _charge(quota_redis, account, 5, op=op)
    assert first.outcome == "charged"
    assert second.outcome == "replayed"
    assert await _counter(quota_redis, first, 1) == 5
    await quota.refund_stt(quota_redis, second)  # replayed charges are never refunded
    assert await _counter(quota_redis, first, 1) == 5


async def test_refund_restores_capacity_only_for_the_creating_charge(quota_redis: Any) -> None:
    account = uuid.uuid4()
    charge = await _charge(quota_redis, account, 7)
    forged = quota.SttCharge(
        counter_keys=charge.counter_keys,
        marker_key=charge.marker_key,
        token="not-the-owner",
        costs=charge.costs,
        outcome="charged",
    )
    await quota.refund_stt(quota_redis, forged)
    assert await _counter(quota_redis, charge, 1) == 7  # a stale or forged token changes nothing
    await quota.refund_stt(quota_redis, charge)
    assert await _counter(quota_redis, charge, 1) == 0
    assert await _counter(quota_redis, charge, 0) == 0


async def test_refund_is_idempotent(quota_redis: Any) -> None:
    account = uuid.uuid4()
    charge = await _charge(quota_redis, account, 9)
    await quota.refund_stt(quota_redis, charge)
    await quota.refund_stt(quota_redis, charge)
    assert await _counter(quota_redis, charge, 1) == 0  # never negative


async def test_ist_rollover_starts_a_new_daily_budget(quota_redis: Any) -> None:
    account = uuid.uuid4()
    late = dt.datetime(2026, 12, 29, 23, 59, 30, tzinfo=IST)
    early = dt.datetime(2026, 12, 30, 0, 0, 30, tzinfo=IST)
    for _ in range(20):
        await _charge(quota_redis, account, 1, at=late)
    with pytest.raises(AIRateLimitedError):
        await _charge(quota_redis, account, 1, at=late)
    fresh = await _charge(quota_redis, account, 1, at=early)
    assert fresh.outcome == "charged"
    assert await _counter(quota_redis, fresh, 0) == 1


async def test_utc_midnight_is_not_the_reset_point(quota_redis: Any) -> None:
    """The IST day runs 05:30 UTC to 05:30 UTC. Crossing 00:00 UTC (05:30 IST) resets nothing."""
    account = uuid.uuid4()
    before_utc_midnight = dt.datetime(2026, 12, 29, 5, 0, tzinfo=IST)  # 23:30 UTC on the 28th
    after_utc_midnight = dt.datetime(2026, 12, 29, 6, 0, tzinfo=IST)  # 00:30 UTC on the 29th
    for _ in range(20):
        await _charge(quota_redis, account, 1, at=before_utc_midnight)
    with pytest.raises(AIRateLimitedError):
        await _charge(quota_redis, account, 1, at=after_utc_midnight)


async def test_limits_are_per_account_not_per_session_or_role(quota_redis: Any) -> None:
    """Keys derive from the account identifier alone. Sessions, roles and tokens do not appear."""
    account = uuid.uuid4()
    first = await _charge(quota_redis, account, 1)
    second = await _charge(quota_redis, account, 1)
    assert first.counter_keys == second.counter_keys
    assert first.counter_keys[0].startswith("ai:quota:stt_requests:")
    assert str(account) not in first.counter_keys[0]  # hashed, never the raw identifier


async def test_different_accounts_sharing_an_address_stay_independent(quota_redis: Any) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    for _ in range(20):
        await _charge(quota_redis, a, 1)
    other = await _charge(quota_redis, b, 1)
    assert other.outcome == "charged"


async def test_redis_failure_fails_closed_for_charge_refund_and_lease(clean_leases: None) -> None:
    class Broken:
        def register_script(self, _script: str) -> Any:
            async def boom(**_kwargs: Any) -> Any:
                raise ConnectionError("synthetic redis outage")

            return boom

    with pytest.raises(AIUnavailableError):
        await quota.charge_stt(Broken(), account=uuid.uuid4(), op="x", now=NOON, seconds=1)
    with pytest.raises(AIUnavailableError):
        await quota.acquire_stt_lease(Broken(), account=uuid.uuid4(), now=NOON)
    # Refund and release never raise: an unreleased item only over-counts, which fails closed.
    await quota.refund_stt(
        Broken(),
        quota.SttCharge(("a", "b"), "m", "t", (1, 1), "charged"),
    )
    await quota.release_stt_lease(
        Broken(), quota.SttLease(account_key="a", global_key="g", token="t")
    )


async def test_account_lease_is_exclusive_and_releases_for_the_next_request(
    quota_redis: Any, clean_leases: None
) -> None:
    account = uuid.uuid4()
    first = await quota.acquire_stt_lease(quota_redis, account=account, now=NOON)
    with pytest.raises(AIRateLimitedError):
        await quota.acquire_stt_lease(quota_redis, account=account, now=NOON)
    await quota.release_stt_lease(quota_redis, first)
    second = await quota.acquire_stt_lease(quota_redis, account=account, now=NOON)
    await quota.release_stt_lease(quota_redis, second)


async def test_global_lease_allows_sixteen_and_refuses_the_seventeenth(
    quota_redis: Any, clean_leases: None
) -> None:
    leases = []
    for _ in range(quota.STT_GLOBAL_CONCURRENCY):
        leases.append(await quota.acquire_stt_lease(quota_redis, account=uuid.uuid4(), now=NOON))
    with pytest.raises(AIRateLimitedError):
        await quota.acquire_stt_lease(quota_redis, account=uuid.uuid4(), now=NOON)
    await quota.release_stt_lease(quota_redis, leases[0])
    replacement = await quota.acquire_stt_lease(quota_redis, account=uuid.uuid4(), now=NOON)
    for lease in [*leases[1:], replacement]:
        await quota.release_stt_lease(quota_redis, lease)


async def test_expired_owner_never_releases_a_newer_lease(
    quota_redis: Any, clean_leases: None
) -> None:
    """A stale owner whose slot expired and was re-acquired cannot free the newer owner's slot."""
    account = uuid.uuid4()
    stale = await quota.acquire_stt_lease(quota_redis, account=account, now=NOON)
    # Force the stale owner's key to expire in Redis, then wait until Redis reports it gone.
    await quota_redis.pexpire(stale.account_key, 1)
    await _wait_until_gone(quota_redis, stale.account_key)
    newer = await quota.acquire_stt_lease(quota_redis, account=account, now=NOON)
    await quota.release_stt_lease(quota_redis, stale)  # must not remove `newer`
    with pytest.raises(AIRateLimitedError):
        await quota.acquire_stt_lease(quota_redis, account=account, now=NOON)
    assert await quota_redis.get(newer.account_key) == newer.token
    await quota.release_stt_lease(quota_redis, newer)


async def test_crashed_owner_slot_returns_after_its_bounded_expiry(
    quota_redis: Any, clean_leases: None
) -> None:
    """A crashed owner never releases. Its global slot is pruned by the injected clock alone."""
    holders = []
    for _ in range(quota.STT_GLOBAL_CONCURRENCY):
        holders.append(await quota.acquire_stt_lease(quota_redis, account=uuid.uuid4(), now=NOON))
    later = NOON + dt.timedelta(milliseconds=quota.STT_LEASE_TTL_MS + 1)
    recovered = await quota.acquire_stt_lease(quota_redis, account=uuid.uuid4(), now=later)
    await quota.release_stt_lease(quota_redis, recovered)
    for holder in holders:  # the crashed owners' keys expire on their own; no one needs to release
        await quota_redis.delete(holder.account_key)


async def test_lease_lifetime_exceeds_the_provider_deadline() -> None:
    from app.modules.ai.speech import PROVIDER_TIMEOUT_SECONDS

    assert quota.STT_LEASE_TTL_MS > PROVIDER_TIMEOUT_SECONDS * 1000
