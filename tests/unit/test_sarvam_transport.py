"""Resilience matrix for the Sarvam transport. Offline: injected MockTransport, injected clock.

Every case states its billing classification. Only failures proven before the first byte is written
may be retried, and only within the bounded attempt count and the deadline.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from app.modules.ai.sarvam.failures import Billing, FailureKind, ProviderFailureError
from app.modules.ai.sarvam.transport import BeforeAttempt, RetryPolicy, SarvamTransport

from tests.unit.sarvam_support import SYNTHETIC_KEY, Clock, Recorder, ok_json, raise_, status

BASE = "https://api.sarvam.ai"


def _transport(recorder: Recorder, clock: Clock, *, attempts: int = 2) -> SarvamTransport:
    return SarvamTransport(
        api_key=SYNTHETIC_KEY,
        transport=httpx.MockTransport(recorder.handler),
        retry=RetryPolicy(max_attempts=attempts, backoff_seconds=0.25),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


async def _call(transport: SarvamTransport, clock: Clock, *, deadline_in: float = 60.0) -> bytes:
    return await transport.post(
        "/speech-to-text",
        build=lambda: {"json": {"probe": True}},
        max_response_bytes=4096,
        deadline=clock.now + deadline_in,
    )


async def _expect(transport: SarvamTransport, clock: Clock) -> ProviderFailureError:
    with pytest.raises(ProviderFailureError) as caught:
        await _call(transport, clock)
    return caught.value


async def test_success_sends_the_documented_auth_header_and_returns_the_body() -> None:
    recorder, clock = Recorder([ok_json({"ok": True})]), Clock()
    body = await _call(_transport(recorder, clock), clock)
    assert body == b'{"ok": true}'
    sent = recorder.requests[0]
    assert sent.method == "POST"
    assert str(sent.url) == f"{BASE}/speech-to-text"
    assert sent.headers["api-subscription-key"] == SYNTHETIC_KEY


async def test_connect_failure_is_proven_not_sent_and_retried_within_the_bound() -> None:
    recorder = Recorder([raise_(httpx.ConnectError("dns")), ok_json({"ok": True})])
    clock = Clock()
    events: list[int] = []

    transport = _transport(recorder, clock)
    body = await transport.post(
        "/speech-to-text",
        build=lambda: {"json": {}},
        max_response_bytes=4096,
        deadline=clock.now + 60,
        before_attempt=_record(events),
    )
    assert body == b'{"ok": true}'
    assert events == [1, 2]  # one durable attempt record per wire attempt
    assert clock.sleeps == [0.25]


async def test_repeated_connect_failure_is_bounded_and_stays_not_sent() -> None:
    recorder = Recorder([raise_(httpx.ConnectError("dns"))])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock), clock)
    assert failure.kind is FailureKind.DNS_OR_CONNECT
    assert failure.billing is Billing.NOT_SENT
    assert len(recorder.requests) == 2  # max_attempts, never more


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (httpx.ConnectTimeout("c"), FailureKind.CONNECT_TIMEOUT),
        (httpx.PoolTimeout("p"), FailureKind.POOL_TIMEOUT),
    ],
)
async def test_connect_and_pool_timeouts_are_not_sent(exc: Exception, kind: FailureKind) -> None:
    recorder = Recorder([raise_(exc)])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock, attempts=1), clock)
    assert failure.kind is kind
    assert failure.billing is Billing.NOT_SENT


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (httpx.WriteTimeout("w"), FailureKind.WRITE_TIMEOUT),
        (httpx.WriteError("w"), FailureKind.WRITE_FAILED),
        (httpx.ReadTimeout("r"), FailureKind.READ_TIMEOUT),
        (httpx.RemoteProtocolError("lost"), FailureKind.LOST_RESPONSE),
        (httpx.ReadError("lost"), FailureKind.LOST_RESPONSE),
    ],
)
async def test_failures_after_submission_are_unknown_and_never_retried(
    exc: Exception, kind: FailureKind
) -> None:
    recorder = Recorder([raise_(exc), ok_json({"ok": True})])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock), clock)
    assert failure.kind is kind
    assert failure.billing is Billing.UNKNOWN
    assert len(recorder.requests) == 1  # a possibly billed call is never blindly repeated
    assert clock.sleeps == []


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (401, FailureKind.AUTHENTICATION),
        (403, FailureKind.AUTHENTICATION),
        (402, FailureKind.INSUFFICIENT_CREDITS),
        (429, FailureKind.RATE_LIMITED),
        (500, FailureKind.SERVER_ERROR),
        (503, FailureKind.SERVER_ERROR),
        (400, FailureKind.REJECTED),
        (422, FailureKind.REJECTED),
    ],
)
async def test_received_error_statuses_are_unknown_and_not_retried(
    code: int, kind: FailureKind
) -> None:
    recorder = Recorder([status(code)])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock), clock)
    assert failure.kind is kind
    assert failure.billing is Billing.UNKNOWN
    assert failure.http_status == code
    assert len(recorder.requests) == 1


async def test_rate_limit_carries_a_bounded_retry_after() -> None:
    recorder = Recorder([status(429, {"Retry-After": "7"})])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock), clock)
    assert failure.retry_after == 7


async def test_malformed_retry_after_is_ignored_and_large_values_are_capped() -> None:
    clock = Clock()
    recorder = Recorder([status(429, {"Retry-After": "soon"})])
    assert (await _expect(_transport(recorder, clock), clock)).retry_after is None
    recorder = Recorder([status(429, {"Retry-After": "999999"})])
    assert (await _expect(_transport(recorder, clock), clock)).retry_after == 3600


async def test_declared_oversized_response_is_refused_before_reading() -> None:
    def huge(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 10, headers={"Content-Length": "999999"})

    recorder = Recorder([huge])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock), clock)
    assert failure.kind is FailureKind.OVERSIZED_RESPONSE
    assert failure.billing is Billing.UNKNOWN


async def test_streamed_oversized_response_is_bounded_without_declared_length() -> None:
    def streamed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 5000)

    recorder = Recorder([streamed])
    clock = Clock()
    failure = await _expect(_transport(recorder, clock), clock)
    assert failure.kind is FailureKind.OVERSIZED_RESPONSE


async def test_deadline_already_passed_sends_nothing() -> None:
    recorder = Recorder([ok_json({"ok": True})])
    clock = Clock()
    failure = await _expect_deadline(_transport(recorder, clock), clock)
    assert failure.kind is FailureKind.DEADLINE_BEFORE_SEND
    assert failure.billing is Billing.NOT_SENT
    assert recorder.requests == []


async def _expect_deadline(transport: SarvamTransport, clock: Clock) -> ProviderFailureError:
    with pytest.raises(ProviderFailureError) as caught:
        await transport.post(
            "/speech-to-text",
            build=lambda: {"json": {}},
            max_response_bytes=4096,
            deadline=clock.now,
        )
    return caught.value


async def test_retry_is_skipped_when_the_backoff_would_pass_the_deadline() -> None:
    recorder = Recorder([raise_(httpx.ConnectError("dns")), ok_json({"ok": True})])
    clock = Clock()
    transport = _transport(recorder, clock)
    with pytest.raises(ProviderFailureError) as caught:
        await transport.post(
            "/speech-to-text",
            build=lambda: {"json": {}},
            max_response_bytes=4096,
            deadline=clock.now + 0.1,  # shorter than the 0.25 s backoff
        )
    assert caught.value.kind is FailureKind.DNS_OR_CONNECT
    assert len(recorder.requests) == 1


async def test_before_attempt_runs_before_every_wire_attempt() -> None:
    recorder = Recorder([raise_(httpx.ConnectError("dns")), ok_json({"ok": True})])
    clock = Clock()
    order: list[str] = []

    async def before(attempt: int) -> None:
        order.append(f"attempt-{attempt}")

    def traced(request: httpx.Request) -> httpx.Response:
        order.append("wire")
        return recorder.handler(request)

    transport = SarvamTransport(
        api_key=SYNTHETIC_KEY,
        transport=httpx.MockTransport(traced),
        retry=RetryPolicy(max_attempts=2, backoff_seconds=0.25),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    await transport.post(
        "/speech-to-text",
        build=lambda: {"json": {}},
        max_response_bytes=4096,
        deadline=clock.now + 60,
        before_attempt=before,
    )
    assert order == ["attempt-1", "wire", "attempt-2", "wire"]


async def test_failing_durable_attempt_record_prevents_any_wire_request() -> None:
    recorder = Recorder([ok_json({"ok": True})])
    clock = Clock()

    async def refuse_to_record(_attempt: int) -> None:
        raise RuntimeError("attempt store unavailable")

    transport = _transport(recorder, clock)
    with pytest.raises(RuntimeError):
        await transport.post(
            "/speech-to-text",
            build=lambda: {"json": {}},
            max_response_bytes=4096,
            deadline=clock.now + 60,
            before_attempt=refuse_to_record,
        )
    assert recorder.requests == []


async def test_cancellation_propagates_unchanged_for_the_caller_to_treat_as_unknown() -> None:
    recorder = Recorder([raise_(asyncio.CancelledError())])
    clock = Clock()
    with pytest.raises(asyncio.CancelledError):
        await _call(_transport(recorder, clock), clock)


async def test_key_never_appears_in_diagnostics() -> None:
    recorder = Recorder([status(500)])
    clock = Clock()
    transport = _transport(recorder, clock)
    failure = await _expect(transport, clock)
    assert SYNTHETIC_KEY not in str(failure)
    assert SYNTHETIC_KEY not in repr(transport)
    assert SYNTHETIC_KEY not in repr(failure.kind)


async def test_production_transport_refuses_plain_http() -> None:
    with pytest.raises(ValueError):
        SarvamTransport(api_key=SYNTHETIC_KEY, base_url="http://insecure.example")


async def test_empty_key_is_refused() -> None:
    with pytest.raises(ValueError):
        SarvamTransport(api_key="", transport=httpx.MockTransport(lambda r: httpx.Response(200)))


def _record(events: list[int]) -> BeforeAttempt:
    async def before(attempt: int) -> None:
        events.append(attempt)

    return before
