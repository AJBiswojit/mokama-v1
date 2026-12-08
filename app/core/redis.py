"""Redis client and connectivity probe.

Part C1: Redis holds OTP hashes, rate-limit counters, short-lived caches and
pub/sub for realtime. Prompt 00 created the client and proved the
connection works with the bounded timeouts readiness needs; Prompt 01 adds the
atomic sliding-window counter used by :mod:`app.core.ratelimit`.

Redis 6.2 compatibility is mandatory (sandbox) alongside Redis 7 (production
and CI), so the probe uses ``PING`` and ``INFO server`` only - no Redis-7-only
commands, options or ACL verbs.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass

import redis.asyncio as redis_asyncio

from app.core.config import Settings
from app.core.db import DependencyCheck, DependencyStatus
from app.core.redaction import redact_diagnostic

#: Lowest server version the code supports (sandbox has Redis 6.2.14).
MIN_SUPPORTED_REDIS: tuple[int, int, int] = (6, 2, 0)


def create_redis(settings: Settings) -> redis_asyncio.Redis:
    """Create the shared async Redis client with bounded timeouts."""
    client: redis_asyncio.Redis = redis_asyncio.Redis.from_url(
        settings.redis_url,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_connect_timeout_seconds,
        health_check_interval=30,
        decode_responses=True,
    )
    return client


def parse_redis_version(raw: str) -> tuple[int, int, int]:
    """Parse a ``redis_version`` string into a comparable 3-tuple.

    Handles release-candidate shapes such as ``7.2.0-rc1`` by ignoring suffixes.
    """
    parts: list[int] = []
    for chunk in raw.split("."):
        digits = ""
        for char in chunk:
            if char.isdigit():
                digits += char
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
        if len(parts) == 3:
            break
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


async def check_redis(client: redis_asyncio.Redis, settings: Settings) -> DependencyCheck:
    """Verify a real round trip plus the supported server version."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:

        async def _probe() -> str:
            pong = await client.ping()
            if not pong:
                raise RuntimeError("PING returned a falsy reply")
            info = await client.info(section="server")
            version = parse_redis_version(str(info.get("redis_version", "0")))
            if version < MIN_SUPPORTED_REDIS:
                raise RuntimeError(
                    "Redis " + ".".join(map(str, version)) + " is below the supported 6.2"
                )
            return "Redis " + ".".join(map(str, version)) + " reachable"

        detail = await asyncio.wait_for(_probe(), timeout=settings.redis_socket_timeout_seconds)
    except TimeoutError:
        return DependencyCheck(
            name="redis",
            status=DependencyStatus.UNAVAILABLE,
            detail=f"timed out after {settings.redis_socket_timeout_seconds}s",
        )
    except Exception as exc:
        return DependencyCheck(
            name="redis",
            status=DependencyStatus.UNAVAILABLE,
            detail=_one_line(exc),
        )
    return DependencyCheck(
        name="redis",
        status=DependencyStatus.OK,
        detail=detail,
        latency_ms=round((loop.time() - started) * 1000, 2),
    )


def _one_line(exc: BaseException) -> str:
    """One-line, credential-free, topology-free description for a public body."""
    text = str(exc) if str(exc).strip() else type(exc).__name__
    return redact_diagnostic(text)


# ===========================================================================
# Atomic sliding-window counter (Prompt 01 item 3)
# ===========================================================================
#
# A fixed-window counter (``INCR`` + ``EXPIRE``) double-counts a burst that
# straddles a window boundary: 60 requests at 11:59:59 and 60 more at 12:00:00
# both pass a "60 per minute" limit. The owner's brief explicitly forbids that
# substitution, so this implements a sliding *log*:
#
#   ZSET member = unique request id, score = arrival time in ms
#   remove entries older than (now - window), then count what remains
#
# Everything happens in one Lua script, so it is atomic across any number of API
# instances and cannot interleave with another process's read-modify-write. The
# script uses only commands present in Redis 6.2 (``TIME``, ``ZADD``,
# ``ZREMRANGEBYSCORE``, ``ZCARD``, ``ZRANGE``, ``PEXPIRE``) - no Redis-7-only
# commands - and reads the clock from the server so instances with skewed clocks
# cannot disagree about where the window is.

#: KEYS[1] = counter key. ARGV = limit, window_ms, member, cost.
#: Returns {allowed, remaining, retry_after_ms, window_ms}.
_SLIDING_WINDOW_SCRIPT = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local member = ARGV[3]
local cost = tonumber(ARGV[4])

-- Server time: every instance sees the same clock, so the window is global.
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local clear_before = now_ms - window_ms

-- Drop entries that have left the window. This is what bounds memory: the
-- sorted set can never hold more than `limit` members.
redis.call('ZREMRANGEBYSCORE', key, '-inf', clear_before)
local count = redis.call('ZCARD', key)

if count + cost <= limit then
  for i = 1, cost do
    redis.call('ZADD', key, now_ms, member .. ':' .. i)
  end
  -- Expire slightly after the window so the key cannot leak if the process
  -- dies between ZADD and EXPIRE (PEXPIRE is refreshed on every allowed call).
  redis.call('PEXPIRE', key, window_ms + 1000)
  return {1, limit - count - cost, 0, window_ms}
end

-- Denied. Retry-After is the time until enough entries leave the window, i.e.
-- until the oldest blocking entry expires. Never return 0: a zero Retry-After
-- makes clients hot-loop.
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_ms = window_ms
if oldest[2] then
  retry_ms = math.floor(tonumber(oldest[2]) + window_ms - now_ms)
  if retry_ms < 1 then retry_ms = 1 end
end
redis.call('PEXPIRE', key, window_ms + 1000)
return {0, 0, retry_ms, window_ms}
"""


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Outcome of one limiter check."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    window_seconds: int

    def headers(self) -> dict[str, str]:
        """Rate-limit headers for either outcome (IETF draft field names)."""
        payload = {
            "RateLimit-Limit": str(self.limit),
            "RateLimit-Remaining": str(self.remaining),
            "RateLimit-Reset": str(self.retry_after_seconds),
            "RateLimit-Policy": f"{self.limit};w={self.window_seconds}",
        }
        if not self.allowed:
            payload["Retry-After"] = str(self.retry_after_seconds)
        return payload


class SlidingWindowLimiter:
    """Atomic sliding-window limiter backed by one Redis script.

    The script is registered once per process with ``SCRIPT LOAD``-style
    caching (redis-py's ``register_script`` re-uses ``EVALSHA`` and falls back to
    ``EVAL`` when the script cache is empty, which happens after a Redis
    restart).
    """

    __slots__ = ("_client", "_script")

    def __init__(self, client: redis_asyncio.Redis) -> None:
        self._client = client
        self._script = client.register_script(_SLIDING_WINDOW_SCRIPT)

    async def hit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
        cost: int = 1,
        member: str | None = None,
    ) -> RateLimitDecision:
        """Record ``cost`` hits against ``key`` and report the decision.

        ``member`` must be unique per request; it defaults to a random UUID so a
        retry of the *same* logical request still consumes a separate slot (a
        rate limit counts requests, not logical operations).
        """
        if limit <= 0:
            raise ValueError("rate limit must be positive")
        if window_seconds <= 0:
            raise ValueError("rate limit window must be positive")
        window_ms = int(window_seconds * 1000)
        unique = member or uuid.uuid4().hex
        raw = await self._script(
            keys=[key],
            args=[limit, window_ms, unique, max(1, cost)],
        )
        allowed, remaining, retry_ms, window_ms_out = (int(value) for value in raw)
        return RateLimitDecision(
            allowed=bool(allowed),
            limit=limit,
            remaining=max(0, remaining),
            # Round up: a Retry-After of 0 while still blocked invites a hot loop.
            retry_after_seconds=max(1, -(-retry_ms // 1000)) if retry_ms else 0,
            window_seconds=max(1, window_ms_out // 1000),
        )

    async def peek(self, key: str, *, window_seconds: int) -> int:
        """Current count in the window, *without* consuming a slot.

        Used by tests and by health/diagnostics paths; never by the request path.
        """
        now_ms = await self._now_ms()
        await self._client.zremrangebyscore(key, "-inf", now_ms - window_seconds * 1000)
        return int(await self._client.zcard(key))

    async def _now_ms(self) -> int:
        seconds, micros = await self._client.time()
        return int(seconds) * 1000 + int(micros) // 1000


def rate_limit_key(namespace: str, policy: str, scope: str) -> str:
    """Build a non-identifying counter key.

    ``scope`` (a user id or client address) is hashed, so a raw phone number,
    email or internal user id never becomes a Redis key - keys are visible to
    anyone with Redis access and end up in slow-log entries. The length is fixed,
    which also bounds memory per key.
    """
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]
    return f"{namespace}:rl:{policy}:{digest}"
