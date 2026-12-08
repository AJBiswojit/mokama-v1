"""Redis client and connectivity probe.

Part C1: Redis holds OTP hashes, rate-limit counters, short-lived caches and
pub/sub for realtime. Prompt 00 only creates the client and proves the
connection works with the bounded timeouts readiness needs.

Redis 6.2 compatibility is mandatory (sandbox) alongside Redis 7 (production
and CI), so the probe uses ``PING`` and ``INFO server`` only - no Redis-7-only
commands, options or ACL verbs.
"""

from __future__ import annotations

import asyncio

import redis.asyncio as redis_asyncio

from app.core.config import Settings
from app.core.db import DependencyCheck, DependencyStatus

#: Lowest server version the code supports (sandbox has Redis 6.2.14).
MIN_SUPPORTED_REDIS: tuple[int, int, int] = (6, 2, 0)


def create_redis(settings: Settings) -> redis_asyncio.Redis:
    """Create the shared async Redis client with bounded timeouts."""
    return redis_asyncio.Redis.from_url(
        settings.redis_url,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_connect_timeout_seconds,
        health_check_interval=30,
        decode_responses=True,
    )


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
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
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
    text = str(exc).strip()
    return (text.splitlines()[0] if text else type(exc).__name__)[:300]
