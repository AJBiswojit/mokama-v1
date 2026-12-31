"""Bounded async HTTP transport for Sarvam. Injected transports only; no network is opened here
unless the caller supplies a production transport.

Rules enforced here:

* Retries happen only for failures that are proven ``NOT_SENT``, up to ``RetryPolicy.max_attempts``.
  Each attempt calls ``before_attempt`` first, so the caller can record a durable attempt before any
  bytes leave. Retries never follow an UNKNOWN outcome.
* Every attempt is bounded by connect, write, read and pool timeouts, and by an absolute deadline.
* Response bodies are read in chunks and stop at ``max_response_bytes``.
* Diagnostics never contain the key, headers, bodies or request content.
* ``asyncio.CancelledError`` propagates unchanged. The caller must treat it as UNKNOWN.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.uow import assert_no_active_transaction
from app.modules.ai.sarvam.contract import AUTH_HEADER, SARVAM_BASE_URL
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError, classify_status

_RETRY_AFTER_CAP_SECONDS = 3600


@dataclass(frozen=True, slots=True)
class Timeouts:
    connect: float = 3.0
    write: float = 10.0
    read: float = 30.0
    pool: float = 3.0


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 2
    backoff_seconds: float = 0.25

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 3:
            raise ValueError("max_attempts must be between 1 and 3")


BeforeAttempt = Callable[[int], Awaitable[None]]


class SarvamTransport:
    def __init__(
        self,
        *,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = SARVAM_BASE_URL,
        timeouts: Timeouts = Timeouts(),
        retry: RetryPolicy = RetryPolicy(),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not api_key:
            raise ValueError("api key is required")
        if not base_url.startswith("https://") and transport is None:
            raise ValueError("production transport requires https")
        self._key = api_key
        self._base_url = base_url
        self._timeouts = timeouts
        self._retry = retry
        self._monotonic = monotonic
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def max_attempts(self) -> int:
        """Wire attempts allowed per logical request. Callers reserve capacity for this many."""
        return self._retry.max_attempts

    def __repr__(self) -> str:  # never expose the key
        return f"SarvamTransport(base_url={self._base_url!r})"

    async def post(
        self,
        path: str,
        *,
        build: Callable[[], dict[str, Any]],
        max_response_bytes: int,
        deadline: float,
        before_attempt: BeforeAttempt | None = None,
    ) -> bytes:
        """Send one logical request, with bounded NOT_SENT-only retries. Returns the 2xx body."""
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise ProviderFailureError(FailureKind.DEADLINE_BEFORE_SEND)
            if before_attempt is not None:
                await before_attempt(attempt)
            try:
                return await self._send_once(
                    path,
                    build(),
                    max_response_bytes=max_response_bytes,
                    remaining=remaining,
                )
            except ProviderFailureError as failure:
                if not failure.proven_not_sent or attempt >= self._retry.max_attempts:
                    raise
                wait = self._retry.backoff_seconds * attempt
                if deadline - self._monotonic() <= wait:
                    raise
                await self._sleep(wait)

    async def _send_once(
        self,
        path: str,
        request: dict[str, Any],
        *,
        max_response_bytes: int,
        remaining: float,
    ) -> bytes:
        # Runtime guard, checked for every wire attempt including retries. A request built inside an
        # open transaction is refused before any byte is written, so it is provably not sent.
        assert_no_active_transaction("sarvam provider request")
        timeouts = httpx.Timeout(
            connect=min(self._timeouts.connect, remaining),
            write=min(self._timeouts.write, remaining),
            read=min(self._timeouts.read, remaining),
            pool=min(self._timeouts.pool, remaining),
        )
        headers = {AUTH_HEADER: self._key, "Accept": "application/json"}
        headers.update(request.get("headers", {}))
        try:
            http_request = self._client.build_request(
                "POST",
                path,
                headers=headers,
                timeout=timeouts,
                json=request.get("json"),
                data=request.get("data"),
                files=request.get("files"),
            )
            response = await self._client.send(http_request, stream=True)
        except httpx.ConnectTimeout as exc:
            raise ProviderFailureError(FailureKind.CONNECT_TIMEOUT) from exc
        except httpx.PoolTimeout as exc:
            raise ProviderFailureError(FailureKind.POOL_TIMEOUT) from exc
        except httpx.ConnectError as exc:
            # Includes name-resolution failures. The request never reached the server.
            raise ProviderFailureError(FailureKind.DNS_OR_CONNECT) from exc
        except httpx.WriteTimeout as exc:
            raise ProviderFailureError(FailureKind.WRITE_TIMEOUT) from exc
        except httpx.WriteError as exc:
            raise ProviderFailureError(FailureKind.WRITE_FAILED) from exc
        except httpx.ReadTimeout as exc:
            raise ProviderFailureError(FailureKind.READ_TIMEOUT) from exc
        except httpx.TransportError as exc:
            raise ProviderFailureError(FailureKind.LOST_RESPONSE) from exc
        try:
            return await self._read_bounded(response, max_response_bytes)
        finally:
            await response.aclose()

    async def _read_bounded(self, response: httpx.Response, limit: int) -> bytes:
        retry_after = _retry_after(response.headers.get("Retry-After"))
        if not 200 <= response.status_code <= 299:
            raise classify_status(response.status_code, retry_after)
        declared = response.headers.get("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            raise ProviderFailureError(FailureKind.OVERSIZED_RESPONSE)
        chunks: list[bytes] = []
        total = 0
        try:
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > limit:
                    raise ProviderFailureError(FailureKind.OVERSIZED_RESPONSE)
                chunks.append(chunk)
        except httpx.TimeoutException as exc:
            raise ProviderFailureError(FailureKind.READ_TIMEOUT) from exc
        except httpx.TransportError as exc:
            raise ProviderFailureError(FailureKind.LOST_RESPONSE) from exc
        return b"".join(chunks)


def _retry_after(value: str | None) -> int | None:
    if value is None or not value.strip().isdigit():
        return None
    return min(int(value), _RETRY_AFTER_CAP_SECONDS)


__all__ = ["BeforeAttempt", "RetryPolicy", "SarvamTransport", "Timeouts"]
