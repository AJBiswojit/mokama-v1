"""Rate limiting: atomicity, boundaries, expiry, outage and configured policy.

Owner correction 5 requires: concurrency, boundary timing, expiration, Redis
outage, independent caller scopes and configured fail-closed behaviour - against
real Redis, because the whole mechanism is a Lua script and a fake would only
test the fake.

Redis here is the sandbox 6.2.14 instance, which also proves the script avoids
Redis-7-only commands.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
import redis.asyncio as redis_asyncio
from app.core.config import AppEnv, Settings
from app.core.errors import RateLimited, RateLimitUnavailable
from app.core.ratelimit import (
    DEFAULT_POLICIES,
    KEY_NAMESPACE,
    RateLimiter,
    RateLimitPolicy,
    user_scope,
)
from app.core.redis import SlidingWindowLimiter, create_redis, rate_limit_key

pytestmark = pytest.mark.integration


def _ns() -> str:
    """A unique key namespace per call.

    Tests used a fixed ``"test"`` namespace plus a module-wide ``FLUSHDB``. Flushing
    the whole logical database is destructive to any other process using db 1 (a
    second pytest run on the same machine, a leftover dev client), and a fixed
    namespace makes the tests order-dependent within the run. A per-call unique
    namespace keeps every assertion local to the test that wrote it.
    """
    return "t-" + uuid.uuid4().hex[:10]


@pytest.fixture
async def redis_client(test_redis_url: str) -> Any:
    """A client in the test namespace (db 1), flushed before and after."""
    client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def limiter(redis_client: Any) -> SlidingWindowLimiter:
    return SlidingWindowLimiter(redis_client)


@pytest.fixture
def rl_settings(test_redis_url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url=test_redis_url,
        rate_limit_default_limit=5,
        rate_limit_default_window_seconds=60,
        ratelimit_fail_closed=True,
    )


# --- window arithmetic -----------------------------------------------------


async def test_exact_limit_is_enforced(limiter: SlidingWindowLimiter) -> None:
    key = rate_limit_key(_ns(), "exact", "caller-1")
    decisions = [await limiter.hit(key, limit=3, window_seconds=60) for _ in range(5)]
    assert [d.allowed for d in decisions] == [True, True, True, False, False]
    assert [d.remaining for d in decisions] == [2, 1, 0, 0, 0]


async def test_retry_after_is_positive_and_bounded(limiter: SlidingWindowLimiter) -> None:
    """``Retry-After: 0`` would make a well-behaved client hot-loop."""
    key = rate_limit_key(_ns(), "retry", "caller-2")
    await limiter.hit(key, limit=1, window_seconds=2)
    denied = await limiter.hit(key, limit=1, window_seconds=2)
    assert denied.allowed is False
    assert 1 <= denied.retry_after_seconds <= 2
    assert denied.headers()["Retry-After"] == str(denied.retry_after_seconds)


async def test_window_expiry_frees_the_budget(limiter: SlidingWindowLimiter) -> None:
    key = rate_limit_key(_ns(), "expiry", "caller-3")
    assert (await limiter.hit(key, limit=1, window_seconds=1)).allowed is True
    assert (await limiter.hit(key, limit=1, window_seconds=1)).allowed is False
    await asyncio.sleep(1.1)
    assert (await limiter.hit(key, limit=1, window_seconds=1)).allowed is True


async def test_sliding_window_does_not_double_count_across_boundaries(
    limiter: SlidingWindowLimiter,
) -> None:
    """The property a fixed-window counter gets wrong.

    With a fixed window, 2 requests at the end of window N and 2 at the start of
    window N+1 would all pass a "2 per window" limit even though 4 arrived within
    one window's width. A sliding log rejects the third.
    """
    key = rate_limit_key(_ns(), "sliding", "caller-4")
    assert (await limiter.hit(key, limit=2, window_seconds=2)).allowed is True
    assert (await limiter.hit(key, limit=2, window_seconds=2)).allowed is True
    # A fixed-window implementation would reset here; a sliding one must not.
    await asyncio.sleep(0.5)
    assert (await limiter.hit(key, limit=2, window_seconds=2)).allowed is False


async def test_key_lifetime_is_bounded(limiter: SlidingWindowLimiter, redis_client: Any) -> None:
    """Memory safety: the counter key must always expire."""
    key = rate_limit_key(_ns(), "ttl", "caller-5")
    await limiter.hit(key, limit=10, window_seconds=5)
    ttl_ms = await redis_client.pttl(key)
    assert 0 < ttl_ms <= 6_000, f"key TTL {ttl_ms}ms must be bounded by the window"
    # The sorted set can never exceed the limit, so a key cannot grow unbounded.
    assert await redis_client.zcard(key) == 1


async def test_counter_grows_with_each_request(
    limiter: SlidingWindowLimiter, redis_client: Any
) -> None:
    """Regression: a *constant* ZSET member makes the limit never fire.

    ``ZADD`` with the same member updates that entry rather than appending, so a
    deterministic member id leaves the sorted set at size 1 forever. The limiter
    therefore must generate a unique member per call - an earlier revision of
    ``RateLimiter.check`` hashed the key and scope into the member, and the limit
    silently stopped enforcing while every other test still passed.
    """
    key = rate_limit_key(_ns(), "growth", "caller-growth")
    for expected in range(1, 4):
        decision = await limiter.hit(key, limit=10, window_seconds=60)
        assert decision.allowed is True
        assert await redis_client.zcard(key) == expected, (
            f"after {expected} requests the window must hold {expected} entries"
        )
        assert decision.remaining == 10 - expected


# --- concurrency -----------------------------------------------------------


async def test_concurrent_requests_admit_exactly_the_limit(limiter: SlidingWindowLimiter) -> None:
    """Atomicity across callers: 50 parallel requests, limit 10 -> exactly 10."""
    key = rate_limit_key(_ns(), "concurrent", "caller-6")
    decisions = await asyncio.gather(
        *[limiter.hit(key, limit=10, window_seconds=60) for _ in range(50)]
    )
    assert sum(1 for d in decisions if d.allowed) == 10


async def test_multiple_instances_share_one_counter(
    redis_client: Any, limiter: SlidingWindowLimiter
) -> None:
    """Two "instances" (separate limiter objects, same Redis) share the budget."""
    other = SlidingWindowLimiter(redis_client)
    key = rate_limit_key(_ns(), "instances", "caller-7")
    first = await limiter.hit(key, limit=2, window_seconds=60)
    second = await other.hit(key, limit=2, window_seconds=60)
    third = await other.hit(key, limit=2, window_seconds=60)
    assert [first.allowed, second.allowed, third.allowed] == [True, True, False]


async def test_independent_scopes_do_not_share_budget(limiter: SlidingWindowLimiter) -> None:
    first = rate_limit_key(_ns(), "scopes", "caller-a")
    second = rate_limit_key(_ns(), "scopes", "caller-b")
    assert (await limiter.hit(first, limit=1, window_seconds=60)).allowed is True
    assert (await limiter.hit(first, limit=1, window_seconds=60)).allowed is False
    assert (await limiter.hit(second, limit=1, window_seconds=60)).allowed is True


# --- key privacy -----------------------------------------------------------


def test_rate_limit_keys_carry_no_identity() -> None:
    """A raw phone number must never become a Redis key."""
    key = rate_limit_key(KEY_NAMESPACE, "otp_request", "+919876543210")
    assert "9876543210" not in key
    assert "+91" not in key
    # Deterministic (so the same caller hits the same counter) and fixed-length.
    assert key == rate_limit_key(KEY_NAMESPACE, "otp_request", "+919876543210")
    assert len(key) == len(rate_limit_key(KEY_NAMESPACE, "otp_request", "+919999999999"))


# --- failure behaviour -----------------------------------------------------


class _BrokenLimiter(SlidingWindowLimiter):
    """A limiter whose Redis calls fail, as during an outage."""

    def __init__(self) -> None:  # pragma: no cover - nothing to initialise
        pass

    async def hit(self, key: str, **kwargs: object) -> Any:
        raise ConnectionError("redis is down")


async def test_fail_closed_policy_rejects_when_redis_is_down(rl_settings: Settings) -> None:
    """Security-critical limiters must refuse, not silently allow."""
    limiter = RateLimiter(_BrokenLimiter(), rl_settings)
    policy = RateLimitPolicy(name="otp_request", limit=5, window_seconds=60, fail_closed=True)
    with pytest.raises(RateLimitUnavailable) as excinfo:
        await limiter.enforce(policy, "caller-9")
    assert excinfo.value.http_status == 503
    assert excinfo.value.code == "RATE_LIMIT_UNAVAILABLE"
    assert "Retry-After" in excinfo.value.headers


async def test_fail_open_policy_degrades_when_redis_is_down(rl_settings: Settings) -> None:
    """A public read-only endpoint may explicitly choose to degrade.

    Requires ``RATELIMIT_FAIL_CLOSED=false``: the global default (True) forces
    every limiter to refuse, so degradation has to be *opted into* twice - once
    deployment-wide and once per policy. That is deliberate; the tests below prove
    each half of the rule independently.
    """
    permissive = rl_settings.model_copy(update={"ratelimit_fail_closed": False})
    limiter = RateLimiter(_BrokenLimiter(), permissive)
    policy = RateLimitPolicy(name="public_read", limit=5, window_seconds=60, fail_closed=False)
    decision = await limiter.check(policy, "caller-10")
    assert decision.allowed is True, "an explicitly fail-open policy must not 503"


async def test_global_fail_open_does_not_weaken_a_fail_closed_policy(
    rl_settings: Settings,
) -> None:
    """``RATELIMIT_FAIL_CLOSED=false`` must not disable security-critical limiters."""
    relaxed = rl_settings.model_copy(update={"ratelimit_fail_closed": False})
    limiter = RateLimiter(_BrokenLimiter(), relaxed)
    policy = RateLimitPolicy(name="otp_request", limit=5, window_seconds=60, fail_closed=True)
    with pytest.raises(RateLimitUnavailable):
        await limiter.check(policy, "caller-14")


async def test_global_fail_closed_overrides_a_fail_open_policy(rl_settings: Settings) -> None:
    """``RATELIMIT_FAIL_CLOSED=true`` is a hard floor, not a default."""
    strict = rl_settings.model_copy(update={"ratelimit_fail_closed": True})
    limiter = RateLimiter(_BrokenLimiter(), strict)
    policy = RateLimitPolicy(name="public_read", limit=5, window_seconds=60, fail_closed=False)
    with pytest.raises(RateLimitUnavailable):
        await limiter.check(policy, "caller-11")


async def test_disabling_the_limiter_is_explicit(rl_settings: Settings) -> None:
    """``RATE_LIMIT_ENABLED=false`` must bypass deliberately, not by accident."""
    disabled = rl_settings.model_copy(update={"rate_limit_enabled": False})
    limiter = RateLimiter(_BrokenLimiter(), disabled)
    decision = await limiter.check(DEFAULT_POLICIES["otp_request"], "caller-12")
    assert decision.allowed is True
    assert decision.remaining == DEFAULT_POLICIES["otp_request"].limit


async def test_enforce_raises_rated_limited_with_headers(rl_settings: Settings) -> None:
    redis_client = create_redis(rl_settings)
    try:
        limiter = RateLimiter(SlidingWindowLimiter(redis_client), rl_settings)
        # Unique policy + scope: this test used a fixed name, and without the old
        # FLUSHDB its counter now survives between runs (60 s window), so a rerun
        # would see the budget already spent.
        policy = RateLimitPolicy(name=f"tight-{uuid.uuid4().hex[:8]}", limit=1, window_seconds=60)
        scope = f"caller-{uuid.uuid4().hex[:8]}"
        await limiter.enforce(policy, scope)
        with pytest.raises(RateLimited) as excinfo:
            await limiter.enforce(policy, scope)
        assert excinfo.value.http_status == 429
        assert excinfo.value.headers["Retry-After"].isdigit()
        assert excinfo.value.details["limit"] == 1
    finally:
        await redis_client.aclose()


# --- policy wiring ---------------------------------------------------------


def test_default_policies_are_security_sensible() -> None:
    assert DEFAULT_POLICIES["otp_request"].fail_closed is True
    assert DEFAULT_POLICIES["login"].fail_closed is True
    assert DEFAULT_POLICIES["otp_request"].limit <= 10
    assert DEFAULT_POLICIES["public_read"].fail_closed is False


def test_user_scope_prefers_the_principal() -> None:
    from starlette.applications import Starlette
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/x",
        "headers": [],
        "query_string": b"",
        "client": ("203.0.113.5", 1234),
        "server": ("testserver", 80),
        "scheme": "http",
        # `client_ip` reads TRUSTED_PROXY_HOPS from app.state.settings. A request
        # is always built by an app in production; a bare scope is only a test
        # artefact, and its default (no app => zero trusted hops) must stay the
        # safe one rather than raising.
        "app": Starlette(),
    }
    request = Request(scope)
    assert user_scope(request) == "anon:203.0.113.5"
    request.state.user_id = "550e8400-e29b-41d4-a716-446655440000"
    assert user_scope(request).startswith("user:")
