"""Rate-limit identity isolation for PIN login (inherited-baseline correction A1).

Two properties are proven against the real Redis sliding window and PostgreSQL:

* Legitimate exhaustion still produces HTTP 429. A peer that exceeds the login policy
  is limited, and the limit is read from ``DEFAULT_POLICIES`` rather than hard-coded.
* Isolation: a different peer that has not exhausted its own window is not limited, so
  an unrelated request returns the ordinary authentication outcome (401), not 429.

Each attempt uses a distinct phone number so that only the per-peer IP limiter can
trigger; the per-account limiter is not exercised here.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from app.core.config import AppEnv, Settings
from app.core.db import create_sessionmaker
from app.core.ratelimit import DEFAULT_POLICIES, RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.main import create_app
from sqlalchemy.ext.asyncio import create_async_engine

from tests.support import unique_test_peer

pytestmark = pytest.mark.integration


class _SettingsService:
    async def get_fresh(self, key: str) -> int:
        return {
            "PIN_LENGTH": 6,
            "OTP_MAX_ATTEMPTS": 5,
            "PIN_MAX_FAILURES": 5,
            "PIN_LOCKOUT_SECONDS": 900,
        }[key]


def _unknown_phone() -> str:
    return "+91" + str(6000000000 + uuid.uuid4().int % 3999999999)[:10]


async def test_exhausted_peer_is_limited_and_a_fresh_peer_is_not(
    test_database_url: str, test_redis_url: str, truncate_tables: None
) -> None:
    engine = create_async_engine(test_database_url, pool_size=5, max_overflow=0)
    sessions = create_sessionmaker(engine)
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        jwt_secrets=["r" * 40],
    )
    redis_client = create_redis(settings)
    app = create_app(settings)
    app.state.sessionmaker = sessions
    app.state.redis = redis_client
    app.state.settings_service = _SettingsService()
    app.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)

    limit = DEFAULT_POLICIES["login"].limit
    exhausted_peer = unique_test_peer()
    fresh_peer = unique_test_peer()
    assert exhausted_peer != fresh_peer
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=app, client=(exhausted_peer, 4001), raise_app_exceptions=False
                ),
                base_url="http://test",
            ) as exhausted,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=app, client=(fresh_peer, 4002), raise_app_exceptions=False
                ),
                base_url="http://test",
            ) as fresh,
        ):
            # Within the policy window every attempt is admitted and fails authentication.
            for _ in range(limit):
                response = await exhausted.post(
                    "/api/v1/auth/pin/login",
                    json={"phone": _unknown_phone(), "pin": "000000"},
                )
                assert response.status_code == 401, response.text

            # Legitimate exhaustion: the next attempt from the same peer is rate limited.
            limited = await exhausted.post(
                "/api/v1/auth/pin/login",
                json={"phone": _unknown_phone(), "pin": "000000"},
            )
            assert limited.status_code == 429, limited.text
            assert limited.headers.get("retry-after") is not None

            # Isolation: an unrelated peer keeps its own window and gets the ordinary
            # authentication outcome, not a rate-limit response.
            unrelated = await fresh.post(
                "/api/v1/auth/pin/login",
                json={"phone": _unknown_phone(), "pin": "000000"},
            )
            assert unrelated.status_code == 401, unrelated.text
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def test_account_scope_limits_one_phone_across_rotating_peers(
    test_database_url: str, test_redis_url: str, truncate_tables: None
) -> None:
    """The per-account login window still applies when the caller rotates peers.

    Each attempt uses a fresh peer, so the per-IP window never fills. Only the account
    scope (HMAC of the phone, same ``login`` policy) can produce the 429.
    """
    engine = create_async_engine(test_database_url, pool_size=5, max_overflow=0)
    sessions = create_sessionmaker(engine)
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_url=test_database_url,
        redis_url=test_redis_url,
        jwt_secrets=["r" * 40],
    )
    redis_client = create_redis(settings)
    app = create_app(settings)
    app.state.sessionmaker = sessions
    app.state.redis = redis_client
    app.state.settings_service = _SettingsService()
    app.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)

    limit = DEFAULT_POLICIES["login"].limit
    phone = _unknown_phone()
    try:
        for _ in range(limit):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=app, client=(unique_test_peer(), 4003), raise_app_exceptions=False
                ),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}
                )
            assert response.status_code == 401, response.text
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=app, client=(unique_test_peer(), 4004), raise_app_exceptions=False
            ),
            base_url="http://test",
        ) as client:
            limited = await client.post(
                "/api/v1/auth/pin/login", json={"phone": phone, "pin": "000000"}
            )
        assert limited.status_code == 429, limited.text
    finally:
        await redis_client.aclose()
        await engine.dispose()
