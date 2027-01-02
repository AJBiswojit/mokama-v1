"""Sarvam job-parse provider over an injected httpx MockTransport. Synthetic key; no network.

These tests exercise the real serialisation and response parsing of the V2 endpoint through the
shared ``LLMProvider`` contract. They are standalone adapter tests: no database, no Redis.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.modules.ai.providers import LLMRequest, NotSentError
from app.modules.ai.sarvam.contract import AUTH_HEADER, LLM_PATH, SARVAM_BASE_URL
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError
from app.modules.ai.sarvam.provider import SarvamJobParseProvider, build_llm_provider
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from pydantic import SecretStr

SYNTHETIC_KEY = "synthetic-key-not-real"
GOOD = (
    '{"title": "Mason for two days", "trade_text": "mason", "job_type": "per_day", '
    '"start_date": "2027-01-04", "end_date": "2027-01-05", "start_time": "09:00", '
    '"end_time": "17:00", "workers_needed": 1, "wage_scope": null, '
    '"wage_per_day_rupees": 800, "rate_per_hour_rupees": null, "max_hours": null, '
    '"location_text": {"state": "Odisha", "district": "Khordha", "block": null, '
    '"locality": null}, "description": "Brick and plaster work at the site", '
    '"language_detected": "en", "missing_fields": [], "uncertain_fields": [], '
    '"confidence": 0.9}'
)


def _body(content: str | None = GOOD, *, finish: str = "stop", usage: Any = "default") -> bytes:
    payload: dict[str, Any] = {
        "id": "chat-synthetic",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish,
            }
        ],
    }
    if usage == "default":
        payload["usage"] = {"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 420}
    elif usage is not None:
        payload["usage"] = usage
    return json.dumps(payload).encode()


def _provider(handler: Any, *, retry: RetryPolicy = RetryPolicy(max_attempts=1)) -> Any:
    transport = SarvamTransport(
        api_key=SYNTHETIC_KEY,
        transport=httpx.MockTransport(handler),
        retry=retry,
        monotonic=_frozen(),
        sleep=_no_sleep,
    )
    return SarvamJobParseProvider(transport, monotonic=_frozen())


async def _no_sleep(_: float) -> None:
    return None


def _frozen() -> Any:
    return lambda: 1000.0


def _request(text: str = "Need two masons in Bengaluru") -> LLMRequest:
    return LLMRequest(
        feature="job_parse", user_text=text, max_output_tokens=512, timeout_seconds=30.0
    )


async def test_request_uses_v2_endpoint_auth_header_and_explicit_null_reasoning() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=_body())

    result = await _provider(handler).complete(_request())
    assert result.text == GOOD
    assert len(seen) == 1
    wire = seen[0]
    assert LLM_PATH == "/v2/chat/completions"
    assert wire.url.path == "/v2/chat/completions"
    assert str(wire.url).startswith(SARVAM_BASE_URL)
    assert wire.headers[AUTH_HEADER] == SYNTHETIC_KEY
    assert "authorization" not in {k.lower() for k in wire.headers}
    body = json.loads(wire.content)
    assert body["model"] == "sarvam-105b"
    assert "reasoning_effort" in body  # present, never omitted
    assert body["reasoning_effort"] is None  # JSON null, never the string "null"
    assert (
        body["max_tokens"] == 512
    )  # explicit ceiling; V2 would otherwise run to the context limit
    assert body["stream"] is False
    assert body["response_format"]["type"] == "json_schema"
    schema = body["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["name"] == "job_parse"
    assert schema["schema"]["additionalProperties"] is False


async def test_user_text_is_sanitised_before_serialisation() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, content=_body())

    private = "Call +919876543210 or upi name@okaxis"
    await _provider(handler).complete(_request(private))
    assert b"+919876543210" not in seen[0]
    assert b"name@okaxis" not in seen[0]


async def test_usage_is_normalised_with_cached_input_never_discounted() -> None:
    provider = _provider(lambda _r: httpx.Response(200, content=_body()))
    result = await provider.complete(_request())
    assert result.usage.input_tokens == 300
    assert result.usage.cached_input_tokens == 0
    assert result.usage.output_tokens == 120


@pytest.mark.parametrize(
    "body",
    [
        _body(usage=None),
        _body(usage={"prompt_tokens": 300, "completion_tokens": 120}),
        _body(usage={"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": None}),
        _body(usage={"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 999}),
        _body(usage={"prompt_tokens": -1, "completion_tokens": 1, "total_tokens": 0}),
        _body(usage={"prompt_tokens": 1.5, "completion_tokens": 1, "total_tokens": 2.5}),
        _body(finish="length"),
        _body(finish="content_filter"),
        _body(content=None),
    ],
)
async def test_unusable_responses_are_unknown_never_free(body: bytes) -> None:
    provider = _provider(lambda _r: httpx.Response(200, content=body))
    with pytest.raises(ProviderFailureError) as caught:
        await provider.complete(_request())
    # Unknown: the provider may have charged, so the caller keeps the reservation protected.
    assert caught.value.proven_not_sent is False
    assert caught.value.kind in {FailureKind.MISSING_USAGE, FailureKind.MALFORMED_RESPONSE}


async def test_http_errors_are_unknown_and_never_retried_by_default() -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "2"}, content=b"{}")

    provider = _provider(handler, retry=RetryPolicy(max_attempts=3))
    with pytest.raises(ProviderFailureError) as caught:
        await provider.complete(_request())
    assert caught.value.kind is FailureKind.RATE_LIMITED
    assert caught.value.proven_not_sent is False
    assert len(calls) == 1  # a received response is never blindly repeated


async def test_connect_failure_is_proven_unsent_and_retried_within_max_attempts() -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("name resolution failed")

    provider = _provider(handler, retry=RetryPolicy(max_attempts=2))
    with pytest.raises(ProviderFailureError) as caught:
        await provider.complete(_request())
    assert caught.value.proven_not_sent is True
    assert len(calls) == 2


async def test_cancellation_during_submission_propagates_unchanged() -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _provider(handler).complete(_request())


async def test_wrong_feature_is_refused_before_any_io() -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=_body())

    request = LLMRequest(
        feature="dispute_summary", user_text="x", max_output_tokens=512, timeout_seconds=30.0
    )
    with pytest.raises(NotSentError):
        await _provider(handler).complete(request)
    assert calls == []


async def test_hostile_input_is_refused_before_any_io() -> None:
    calls: list[int] = []

    def handler(_r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=_body())

    # An input the local builder refuses must never reach the wire.
    with pytest.raises(NotSentError):
        await _provider(handler).complete(_request("x" * 200_000))
    assert calls == []


def test_build_provider_fails_closed_without_a_real_configuration() -> None:
    base = Settings(_env_file=None)
    assert build_llm_provider(base.model_copy(update={"llm_provider": "fake"})) is None
    assert (
        build_llm_provider(base.model_copy(update={"llm_provider": "sarvam", "llm_api_key": None}))
        is None
    )
    configured = base.model_copy(
        update={"llm_provider": "SARVAM", "llm_api_key": SecretStr(SYNTHETIC_KEY)}
    )
    provider = build_llm_provider(configured)
    assert isinstance(provider, SarvamJobParseProvider)
    assert provider.max_attempts == 2
    assert provider.input_overhead_chars > 600
