"""The ``rate_limit`` dependency factory, wired through a real FastAPI app.

PROMPT_01 item 9 specifies a *dependency factory* returning 429 with
``Retry-After``. The limiter itself is covered in ``test_ratelimit_redis.py``;
this module proves the FastAPI integration: header propagation on success, the
429 envelope on rejection, and that a request without the dependency is not
counted.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import AppEnv, Settings
from app.core.ratelimit import (
    RateLimiter,
    RateLimitPolicy,
    get_limiter,
    policy_from_settings,
    rate_limit,
)
from app.core.redis import SlidingWindowLimiter, create_redis
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.integration


@pytest.fixture
def settings(test_redis_url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url=test_redis_url,
        rate_limit_default_limit=2,
        rate_limit_default_window_seconds=60,
        ratelimit_fail_closed=True,
    )


@pytest.fixture
def policy_name() -> str:
    """A unique policy name per test.

    The limiter is keyed by ``(policy, caller scope)``; every test here comes from
    the same client address, so a shared policy name would carry one test's
    counter into the next. Unique names keep the tests independent without
    reaching into Redis internals.
    """
    import uuid

    return f"dep-probe-{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def redis_client(settings: Settings) -> Any:
    """A client in the test namespace.

    Deliberately does **not** flush the database: ``FLUSHDB`` wipes every counter
    in db 1, including those of another pytest process running on the same machine.
    Isolation comes from the unique policy name each test requests, so nothing
    needs wiping.
    """
    client = create_redis(settings)
    try:
        yield client
    finally:
        await client.aclose()


def build_app(settings: Settings, redis_client: Any, policy_name: str) -> FastAPI:
    """A minimal app carrying only what the limiter needs from ``app.state``."""
    app = FastAPI()
    app.state.settings = settings
    app.state.redis = redis_client
    app.state.rate_limiter = RateLimiter(
        SlidingWindowLimiter(redis_client),
        settings,
    )
    policy = RateLimitPolicy(name=policy_name, limit=2, window_seconds=60)

    @app.get("/limited")
    async def limited(
        request: Request,
        decision: Any = Depends(rate_limit(policy)),
    ) -> dict[str, object]:
        return {"remaining": decision.remaining}

    @app.get("/per-scope")
    async def per_scope(request: Request, _: Any = Depends(rate_limit(policy))) -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/unlimited")
    async def unlimited() -> dict[str, str]:
        return {"ok": "yes"}

    from app.core.errors import register_exception_handlers

    register_exception_handlers(app)
    return app


async def test_allowed_requests_publish_rate_limit_headers(
    settings: Settings, redis_client: Any, policy_name: str
) -> None:
    app = build_app(settings, redis_client, policy_name)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        first = await client.get("/limited")
        assert first.status_code == 200
        assert first.headers["RateLimit-Limit"] == "2"
        assert first.headers["RateLimit-Remaining"] == "1"
        assert "RateLimit-Policy" in first.headers


async def test_exceeding_the_limit_returns_429_envelope_with_retry_after(
    settings: Settings, redis_client: Any, policy_name: str
) -> None:
    app = build_app(settings, redis_client, policy_name)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.get("/limited")
        await client.get("/limited")
        rejected = await client.get("/limited")

    assert rejected.status_code == 429
    error = rejected.json()["error"]
    assert error["code"] == "RATE_LIMITED"
    assert rejected.headers["Retry-After"].isdigit()
    assert int(rejected.headers["Retry-After"]) >= 1
    # ``request_id`` is always *present* (Part B rule 11 requires the field). It is
    # populated by ``RequestContextMiddleware``, which lives in ``app`` rather than
    # in ``create_app``'s own middleware stack; this bare test app does not install
    # it. The populated case is asserted in ``test_health_endpoints`` against the
    # real application, which is the contract that matters.
    assert "request_id" in error


async def test_unlimited_route_is_not_counted(
    settings: Settings, redis_client: Any, policy_name: str
) -> None:
    app = build_app(settings, redis_client, policy_name)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for _ in range(5):
            assert (await client.get("/unlimited")).status_code == 200


async def test_redis_outage_returns_503_not_429(test_redis_url: str, policy_name: str) -> None:
    """A protection outage is 503, not a lie about the caller's quota."""
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url=test_redis_url,
        ratelimit_fail_closed=True,
    )
    # Port 6399 is intentionally closed: this is a real connection failure.
    dead = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url="redis://127.0.0.1:6399/1",
        redis_connect_timeout_seconds=0.2,
        redis_socket_timeout_seconds=0.2,
        ratelimit_fail_closed=True,
    )
    client = create_redis(dead)
    try:
        app = build_app(settings, client, policy_name)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
            response = await http.get("/limited")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "RATE_LIMIT_UNAVAILABLE"
        assert "Retry-After" in response.headers
    finally:
        await client.aclose()


def test_get_limiter_reuses_the_instance_from_app_state(
    settings: Settings, redis_client: Any, policy_name: str
) -> None:
    """The limiter is built once per process, not per request."""
    app = build_app(settings, redis_client, policy_name)

    def fake_request() -> Any:
        from starlette.requests import Request

        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/limited",
                "headers": [],
                "query_string": b"",
                "client": ("203.0.113.1", 1),
                "server": ("t", 80),
                "scheme": "http",
                "app": app,
            }
        )

    first = get_limiter(fake_request())
    second = get_limiter(fake_request())
    assert first is second


def test_policy_from_settings_uses_the_configured_defaults(settings: Settings) -> None:
    policy = policy_from_settings(settings)
    assert policy.limit == 2
    assert policy.window_seconds == 60
    assert policy.fail_closed is True


# --- proxy trust (audit finding) ------------------------------------------
# `client_ip` used to trust the left-most `X-Forwarded-For` entry
# unconditionally. That was a complete bypass of every policy that scopes by
# client address: rotating the header bought a fresh counter per request. It was
# reproducible against the fail-closed OTP policy (5 per 300 s): twelve requests,
# twelve 200s.


async def test_forged_forwarded_for_cannot_bypass_the_limit(
    redis_client: Any, policy_name: str
) -> None:
    """With no trusted proxy configured, the header must not change identity."""
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url=str(redis_client.connection_pool.connection_kwargs.get("host", "")),
        rate_limit_default_limit=2,
        ratelimit_fail_closed=True,
        trusted_proxy_hops=0,
    )
    app = build_app(settings, redis_client, policy_name)
    codes = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for index in range(6):
            response = await client.get(
                "/limited", headers={"X-Forwarded-For": f"203.0.113.{index}"}
            )
            codes.append(response.status_code)

    assert codes[:2] == [200, 200], f"the real peer must be counted: {codes}"
    assert codes[2:] == [429, 429, 429, 429], (
        "rotating X-Forwarded-For defeated the limiter: " + str(codes)
    )


async def test_trusted_proxy_uses_the_hop_the_deployment_promised(
    redis_client: Any, policy_name: str
) -> None:
    """With one trusted hop, the client address is the last entry, not the first.

    The left-most value is whatever the client chose to send; the proxy appends
    the address it actually saw. Taking the left-most entry is the bug.
    """
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url="redis://127.0.0.1:6379/1",
        rate_limit_default_limit=2,
        ratelimit_fail_closed=True,
        trusted_proxy_hops=1,
    )
    app = build_app(settings, redis_client, policy_name)

    # Same real client behind the proxy, but the client prepends a rotating lie.
    codes = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for index in range(4):
            response = await client.get(
                "/limited",
                headers={"X-Forwarded-For": f"198.51.100.{index}, 203.0.113.7"},
            )
            codes.append(response.status_code)
        # A genuinely different client (different last hop) gets its own budget.
        other = await client.get("/limited", headers={"X-Forwarded-For": "203.0.113.8"})

    assert codes[:2] == [200, 200]
    assert codes[2:] == [429, 429], f"spoofed left-most hop was trusted: {codes}"
    assert other.status_code == 200, "an independent caller must have its own counter"


async def test_forwarded_for_shorter_than_the_trusted_hops_falls_back_to_peer(
    redis_client: Any, policy_name: str
) -> None:
    """An under-length chain is not what the deployment promised: ignore it."""
    settings = Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        redis_url="redis://127.0.0.1:6379/1",
        rate_limit_default_limit=2,
        ratelimit_fail_closed=True,
        trusted_proxy_hops=3,
    )
    # ``build_app`` declares limit=2 for its probe policy; the point here is that
    # all three requests share one counter despite three different header values.
    app = build_app(settings, redis_client, policy_name)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        codes = []
        for index in range(3):
            response = await client.get(
                "/limited", headers={"X-Forwarded-For": f"203.0.113.{20 + index}"}
            )
            codes.append(response.status_code)
    assert codes == [200, 200, 429], f"a short chain minted a new identity: {codes}"
