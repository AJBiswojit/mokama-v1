"""CAPTCHA verification boundary for public authentication requests."""

from __future__ import annotations

from typing import Protocol

import httpx
from pydantic import SecretStr

from app.core.errors import ServiceUnavailable
from app.core.uow import assert_no_active_transaction

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


class CaptchaVerifier(Protocol):
    async def verify(self, token: str, remote_ip: str) -> bool: ...


class TurnstileVerifier:
    """Cloudflare Turnstile siteverify adapter; no success-on-error fallback."""

    def __init__(
        self,
        secret: SecretStr,
        *,
        timeout_seconds: float = 3.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._secret = secret
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def verify(self, token: str, remote_ip: str) -> bool:
        assert_no_active_transaction("CAPTCHA provider call")
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds, transport=self._transport
            ) as client:
                response = await client.post(
                    TURNSTILE_VERIFY_URL,
                    data={
                        "secret": self._secret.get_secret_value(),
                        "response": token,
                        "remoteip": remote_ip,
                    },
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ServiceUnavailable(details={"reason": "captcha_unavailable"}) from exc
        return isinstance(payload, dict) and payload.get("success") is True


__all__ = ["CaptchaVerifier", "TurnstileVerifier"]
