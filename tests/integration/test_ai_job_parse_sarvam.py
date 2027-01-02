"""Job parsing through the real asynchronous Sarvam adapter, over a mocked HTTP transport.

Real PostgreSQL and real Redis. The provider is ``SarvamJobParseProvider`` on an injected httpx
``MockTransport``. Every credential is synthetic. No network leaves the process. Prices are the
explicitly synthetic intro fixtures already used by the AI suite.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from app.core.clock import FrozenClock
from app.core.errors import AppError, ExternalCallInTransaction
from app.core.uow import UnitOfWork, in_transaction
from app.modules.ai import consent, repository
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.circuit import _epoch_ms
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.pricing import IST, sarvam_105b_intro_versions
from app.modules.ai.providers import LLMRequest
from app.modules.ai.sarvam.provider import SarvamJobParseProvider
from app.modules.ai.sarvam.transport import RetryPolicy, SarvamTransport
from sqlalchemy import text

from tests.integration.ai_consent_support import grant_ai, quota_redis, seed_wage_ceiling  # noqa: F401
from tests.integration.jobs_support import make_employer, reference_data

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
BREAKER_KEY = "ai:circuit:sarvam:job_parse"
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
TEXT = "Need two masons in Bengaluru for tiling work this Friday"
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
# Synthetic intro prices: 300 input tokens at ₹10/1M and 120 output tokens at ₹25/1M.
EXPECTED_ACTUAL = 300 * 10 + 120 * 25


def _ok(content: str = GOOD) -> httpx.Response:
    payload = {
        "id": "chat-synthetic",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 420},
    }
    return httpx.Response(200, content=json.dumps(payload).encode())


class Script:
    """Per-wire-attempt behaviour. Each entry is a handler (sync or async) for one attempt."""

    def __init__(self, *steps: Callable[[httpx.Request], Any]) -> None:
        self._steps = list(steps)
        self.requests: list[httpx.Request] = []
        # Evidence for provider isolation: whether a database transaction was open at each send.
        self.transaction_open_at_send: list[bool] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.transaction_open_at_send.append(in_transaction())
        index = min(len(self.requests), len(self._steps)) - 1
        result = self._steps[index](request)
        if inspect.isawaitable(result):
            response: httpx.Response = await result
            return response
        assert isinstance(result, httpx.Response)
        return result


def _connect_error(_r: httpx.Request) -> Any:
    raise httpx.ConnectError("synthetic name resolution failure")


def _read_timeout(_r: httpx.Request) -> Any:
    raise httpx.ReadTimeout("synthetic read timeout")


def _lost(_r: httpx.Request) -> Any:
    raise httpx.RemoteProtocolError("synthetic lost response")


def _provider(script: Script, *, max_attempts: int = 2) -> SarvamJobParseProvider:
    transport = SarvamTransport(
        api_key="synthetic-key-not-real",
        transport=httpx.MockTransport(script),
        retry=RetryPolicy(max_attempts=max_attempts),
        sleep=_no_sleep,
    )
    return SarvamJobParseProvider(transport)


async def _no_sleep(_: float) -> None:
    return None


async def _seed(sessionmaker: Any) -> uuid.UUID:
    await seed_wage_ceiling(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    return account


async def _rows(sessionmaker: Any) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        states = (
            (await uow.session.execute(text("SELECT state FROM ai_reservations"))).scalars().all()
        )
        attempts = (
            (await uow.session.execute(text("SELECT state FROM ai_attempts ORDER BY attempt_no")))
            .scalars()
            .all()
        )
        jobs = (await uow.session.execute(text("SELECT count(*) FROM jobs"))).scalar_one()
        counters = (
            await uow.session.execute(
                text(
                    "SELECT committed_micro_inr, reserved_micro_inr, unknown_micro_inr "
                    "FROM ai_budget_counters WHERE scope = 'global' AND period_key = '2026-12'"
                )
            )
        ).first()
    c = counters or (0, 0, 0)
    return {
        "reservation_states": list(states),
        "attempt_states": list(attempts),
        "jobs": int(jobs),
        "committed": int(c[0]),
        "reserved": int(c[1]),
        "unknown": int(c[2]),
    }


@pytest.fixture(autouse=True)
async def _fresh_breaker(quota_redis: Any) -> Any:
    """The breaker is global per provider and feature, so each test starts with a closed circuit."""
    await quota_redis.delete(BREAKER_KEY)
    yield
    await quota_redis.delete(BREAKER_KEY)


async def _run(sessionmaker: Any, quota_redis: Any, provider: Any, *, key: str, **kw: Any) -> Any:
    account = kw.pop("account")
    return await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key=key,
        now=NOW,
        quota_client=quota_redis,
        **kw,
    )


async def test_a_success_returns_draft_through_v2_and_commits_exact_usage(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    script = Script(lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key="a-success", account=account
    )
    assert outcome.status == "draft" and outcome.draft is not None
    assert outcome.draft.trade_text == "mason"
    assert len(script.requests) == 1
    assert script.transaction_open_at_send == [False]  # no open transaction at the wire
    assert script.requests[0].url.path == "/v2/chat/completions"
    body = json.loads(script.requests[0].content)
    assert body["reasoning_effort"] is None
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["committed"]
    assert rows["attempt_states"] == ["succeeded"]
    assert rows["committed"] == EXPECTED_ACTUAL
    assert rows["reserved"] == 0 and rows["unknown"] == 0
    assert rows["jobs"] == 0


async def test_b_proven_unsent_failure_is_retried_once_and_billed_once(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    script = Script(_connect_error, lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key="b-retry", account=account
    )
    assert outcome.status == "draft"
    assert len(script.requests) == 2
    assert script.transaction_open_at_send == [False, False]  # initial and retry, both isolated
    rows = await _rows(sessionmaker)
    assert rows["attempt_states"] == ["failed_before_send", "succeeded"]
    assert rows["reservation_states"] == ["committed"]
    assert rows["committed"] == EXPECTED_ACTUAL
    assert rows["reserved"] == 0


async def test_c_exhausted_unsent_failures_release_the_remaining_reservation(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    script = Script(_connect_error, _connect_error)
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key="c-exhausted", account=account
    )
    assert outcome.status == "manual_fallback" and outcome.reason == "not_sent"
    assert len(script.requests) == 2
    rows = await _rows(sessionmaker)
    assert rows["attempt_states"] == ["failed_before_send", "failed_before_send"]
    assert rows["reservation_states"] == ["released"]
    assert rows["committed"] == 0 and rows["reserved"] == 0 and rows["unknown"] == 0


@pytest.mark.parametrize(
    ("step", "reason"),
    [(_read_timeout, "unknown_outcome"), (_lost, "unknown_outcome")],
    ids=["read_timeout", "lost_response"],
)
async def test_d_e_uncertain_delivery_stays_reserved_and_is_never_repeated(
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Any,
    step: Callable[[httpx.Request], Any],
    reason: str,
) -> None:
    account = await _seed(sessionmaker)
    script = Script(step, lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key=f"unk-{reason}", account=account
    )
    assert outcome.status == "manual_fallback" and outcome.reason == reason
    assert len(script.requests) == 1  # never blindly retried after a possibly-processed request
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["unknown"]
    assert rows["attempt_states"] == ["unknown"]
    assert rows["unknown"] > 0


async def test_f_invalid_model_output_keeps_the_charge_and_refuses_the_draft(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    script = Script(lambda _r: _ok("this is not json"))
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key="f-invalid", account=account
    )
    assert outcome.status == "manual_fallback" and outcome.reason == "invalid_output"
    assert outcome.draft is None
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["committed"]
    assert rows["committed"] == EXPECTED_ACTUAL  # billed and kept, never reduced silently
    assert rows["jobs"] == 0


async def test_g_response_without_trustworthy_usage_is_unknown_not_free(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    no_usage = httpx.Response(
        200,
        content=json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": GOOD},
                        "finish_reason": "stop",
                    }
                ]
            }
        ).encode(),
    )
    script = Script(lambda _r: no_usage)
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key="g-usage", account=account
    )
    assert outcome.status == "manual_fallback" and outcome.reason == "unknown_outcome"
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["unknown"]
    assert rows["committed"] == 0 and rows["unknown"] > 0


async def test_h_accounting_write_failure_after_submission_is_unknown(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, monkeypatch: Any
) -> None:
    account = await _seed(sessionmaker)

    async def broken_settlement(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("synthetic write failure")

    monkeypatch.setattr("app.modules.ai.job_parse.budget.record_success", broken_settlement)
    script = Script(lambda _r: _ok())
    outcome = await _run(
        sessionmaker, quota_redis, _provider(script), key="h-write", account=account
    )
    assert outcome.status == "manual_fallback" and outcome.reason == "accounting_failed"
    assert len(script.requests) == 1
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["unknown"]
    assert rows["attempt_states"] == ["unknown"]


async def test_i_cancellation_during_submission_is_unknown_and_propagates(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)

    def cancelled(_r: httpx.Request) -> Any:
        raise asyncio.CancelledError()

    script = Script(cancelled)
    with pytest.raises(asyncio.CancelledError):
        await _run(sessionmaker, quota_redis, _provider(script), key="i-cancel", account=account)
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["unknown"]
    assert rows["attempt_states"] == ["unknown"]


async def test_j_consent_withdrawn_between_attempts_stops_the_retry(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    clock = FrozenClock(NOW)

    async def withdraw_then_fail(_r: httpx.Request) -> Any:
        await consent.withdraw(
            sessionmaker,
            clock,
            account=account,
            purpose=consent.PURPOSE_AI_PROCESSING,
            ip_hash="0" * 64,
            agent="synthetic-withdraw",
        )
        raise httpx.ConnectError("synthetic")

    script = Script(withdraw_then_fail, lambda _r: _ok())
    with pytest.raises(AppError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), key="j-withdraw", account=account)
    assert caught.value.code == "AI_CONSENT_REQUIRED"
    assert len(script.requests) == 1  # no fresh submission after withdrawal
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["released"]
    assert rows["attempt_states"] == ["failed_before_send"]
    assert rows["reserved"] == 0 and rows["committed"] == 0


async def test_k_price_expiry_between_attempts_stops_the_retry(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    clock_holder = {"at": NOW}

    def expire_then_fail(_r: httpx.Request) -> Any:
        clock_holder["at"] = dt.datetime(2027, 1, 1, 0, 0, tzinfo=IST)  # exclusive cutoff
        raise httpx.ConnectError("synthetic")

    script = Script(expire_then_fail, lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as caught:
        await _run(
            sessionmaker,
            quota_redis,
            _provider(script),
            key="k-expiry",
            account=account,
            clock=lambda: clock_holder["at"],
        )
    assert caught.value.details.get("reason") == "price_unavailable"
    assert len(script.requests) == 1
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["released"]
    assert rows["reserved"] == 0


async def test_l_breaker_opened_by_another_instance_stops_the_retry(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)

    async def open_circuit_then_fail(_r: httpx.Request) -> Any:
        await quota_redis.hset(
            BREAKER_KEY, mapping={"state": "open", "opened_at": _epoch_ms(NOW), "failures": 0}
        )
        raise httpx.ConnectError("synthetic")

    script = Script(open_circuit_then_fail, lambda _r: _ok())
    with pytest.raises(AIUnavailableError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), key="l-breaker", account=account)
    assert caught.value.details.get("reason") == "circuit_open"
    assert len(script.requests) == 1
    rows = await _rows(sessionmaker)
    assert rows["reservation_states"] == ["released"]
    assert rows["reserved"] == 0


async def test_identical_replay_submits_once_and_conflicting_intent_is_refused(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    script = Script(lambda _r: _ok())
    provider = _provider(script)
    first = await _run(sessionmaker, quota_redis, provider, key="replay", account=account)
    second = await _run(sessionmaker, quota_redis, provider, key="replay", account=account)
    assert first.status == "draft"
    assert second.reason == "replay_not_resubmitted"
    assert len(script.requests) == 1  # one economic submission
    rows = await _rows(sessionmaker)
    assert rows["committed"] == EXPECTED_ACTUAL
    with pytest.raises(AppError):
        await parse_job_text(
            sessionmaker,
            gate=ENABLED,
            provider=provider,
            account=account,
            text="a different request with the same key",
            key="replay",
            now=NOW,
            quota_client=quota_redis,
        )
    assert len(script.requests) == 1


async def test_provider_request_refused_inside_an_open_transaction_is_never_sent(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Runtime guard: a provider call issued inside an open transaction never reaches the wire."""
    script = Script(lambda _r: _ok())
    provider = _provider(script)
    async with UnitOfWork(sessionmaker):
        with pytest.raises(ExternalCallInTransaction):
            await provider.complete(
                LLMRequest(
                    feature="job_parse",
                    user_text=TEXT,
                    max_output_tokens=512,
                    timeout_seconds=30.0,
                )
            )
    assert script.requests == []
