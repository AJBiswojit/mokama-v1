from __future__ import annotations

from collections.abc import Awaitable, Callable
from urllib.parse import parse_qs

import httpx
import pytest
from app.core.errors import ServiceUnavailable
from app.modules.auth.captcha import TURNSTILE_VERIFY_URL, TurnstileVerifier
from pydantic import SecretStr

pytestmark = pytest.mark.unit


class _Transport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Callable[[httpx.Request], Awaitable[httpx.Response]]) -> None:
        self.handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.handler(request)


async def test_turnstile_adapter_verifies_through_configured_provider() -> None:
    observed: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TURNSTILE_VERIFY_URL
        form_data = parse_qs(request.content.decode())
        observed.update({key: values[0] for key, values in form_data.items()})
        return httpx.Response(200, json={"success": True})

    verifier = TurnstileVerifier(
        SecretStr("synthetic-captcha-secret"), transport=_Transport(handler)
    )
    assert await verifier.verify("synthetic-captcha-token", "192.0.2.55")
    assert observed == {
        "secret": "synthetic-captcha-secret",
        "response": "synthetic-captcha-token",
        "remoteip": "192.0.2.55",
    }


async def test_turnstile_rejects_false_and_provider_failure_fails_closed() -> None:
    async def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False})

    async def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    verifier = TurnstileVerifier(
        SecretStr("synthetic-captcha-secret"), transport=_Transport(rejected)
    )
    assert not await verifier.verify("synthetic-token", "192.0.2.56")

    verifier = TurnstileVerifier(
        SecretStr("synthetic-captcha-secret"), transport=_Transport(unavailable)
    )
    with pytest.raises(ServiceUnavailable):
        await verifier.verify("synthetic-token", "192.0.2.56")
