"""HTTP helpers shared by tests.

We call the ASGI app directly through ``httpx.ASGITransport`` instead of
Starlette's ``TestClient``: the installed Starlette version emits a deprecation
warning for ``TestClient`` ("install httpx2"), and the suite treats warnings as
errors for our own modules. The async transport also exercises the real async
code paths that production uses.
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx


def unique_test_peer() -> str:
    """A client address that no other test invocation shares.

    Rate-limit counters live in one shared Redis namespace and are not cleared between
    tests (only PostgreSQL is truncated). Drawing from a small pool such as
    ``198.51.100.1-240`` lets two tests share a sliding window, so one test's failed
    logins can make another test's legitimate request return 429. A 96-bit random
    host part in the IPv6 documentation prefix (2001:db8::/32) makes that collision
    practically impossible while keeping each peer's counter isolated.
    """
    return str(
        ipaddress.IPv6Address(
            0x20010DB8000000000000000000000000 | (uuid.uuid4().int & ((1 << 96) - 1))
        )
    )


@asynccontextmanager
async def lifespan_client(
    app: object, *, base_url: str = "http://testserver"
) -> AsyncIterator[httpx.AsyncClient]:
    """Client that runs the app's lifespan (creating engine/redis) then closes it."""
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with (
        app.router.lifespan_context(app),  # type: ignore[attr-defined]
        httpx.AsyncClient(transport=transport, base_url=base_url) as client,
    ):
        yield client


@asynccontextmanager
async def bare_client(
    app: object, *, base_url: str = "http://testserver"
) -> AsyncIterator[httpx.AsyncClient]:
    """Client without lifespan, for tests that inject their own app state."""
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        yield client


# --- Prompt 01: shared assertions -----------------------------------------


def assert_error_envelope(
    response: httpx.Response,
    *,
    code: str | None = None,
    status: int | None = None,
    message_code: str | None = None,
) -> dict[str, object]:
    """Assert the Part B rule 11 envelope and return the ``error`` object.

    One helper instead of repeating five assertions in every test: the envelope
    is the contract every client depends on, so a single regression should fail
    one obvious way. ``request_id`` is required and non-empty on every response -
    a correlation id that is sometimes absent is worse than none, because support
    cannot tell when to trust it.
    """
    if status is not None:
        assert response.status_code == status, (
            f"expected HTTP {status}, got {response.status_code}: {response.text[:400]}"
        )
    payload = response.json()
    assert isinstance(payload, dict), f"error body must be an object, got {type(payload).__name__}"
    assert set(payload) == {"error"}, f"envelope must contain only 'error', got {sorted(payload)}"
    error = payload["error"]
    assert isinstance(error, dict)
    for field in ("code", "message", "details", "request_id"):
        assert field in error, f"envelope missing {field!r}: {sorted(error)}"
    assert isinstance(error["code"], str) and error["code"], "code must be a non-empty string"
    assert isinstance(error["message"], str) and error["message"], "message must be non-empty"
    assert isinstance(error["details"], dict), "details must be an object"
    assert isinstance(error["request_id"], str) and error["request_id"], (
        "request_id must be present so failures can be correlated"
    )
    if code is not None:
        assert error["code"] == code, f"expected code {code!r}, got {error['code']!r}"
    if message_code is not None:
        assert error.get("message_code") == message_code
    return error


def assert_no_secret_leak(text: str, secrets: list[str]) -> None:
    """Assert none of ``secrets`` appears in ``text`` (logs, bodies, headers)."""
    for secret in secrets:
        assert secret not in text, f"a sensitive value leaked into output: {secret[:3]}..."
