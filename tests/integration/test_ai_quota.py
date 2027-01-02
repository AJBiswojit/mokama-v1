# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Prompt 19 Batch 19A: individual AI quotas on shared Redis.

Real Redis (the suite's test instance) and real PostgreSQL. No mocks of the quota store. Synthetic
accounts; the fake provider makes no outbound traffic. Every IST boundary is driven by an explicit
injected instant, so no test waits for a wall-clock day to pass.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.ai import AIAttempt, AIReservation
from app.main import create_app
from app.modules.ai import quota
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.consent import ConsentRequiredError
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.pricing import IST
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage
from redis.asyncio import Redis
from sqlalchemy import func, select

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.jobs_support import add_auth_session, client_for, headers
from tests.integration.requests_support import make_employer, reference_data

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
TEXT = "Need two masons in Bengaluru for tiling work this Friday"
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
USAGE = LLMUsage(input_tokens=300, cached_input_tokens=0, output_tokens=120)
POLICY = quota.JOB_PARSE_DAILY


def _at(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> dt.datetime:
    return dt.datetime(year, month, day, hour, minute, second, tzinfo=IST)


async def _charge(client: Redis, account: uuid.UUID, op: str, now: dt.datetime) -> quota.Charge:
    return await quota.charge(client, policy=POLICY, account=account, op=op, now=now)


async def _counter_value(client: Redis, account: uuid.UUID, now: dt.datetime) -> int:
    counter, _marker = quota.keys_for(POLICY, account=account, op="x", now=now)
    raw = await client.get(counter)
    return int(raw or 0)


# ----------------------------------------------------------------------------- pure window rules


def test_ist_day_boundary_is_asia_kolkata_midnight() -> None:
    """18:29:59 UTC is still the same IST day; 18:30:00 UTC is the next IST day (UTC+05:30)."""
    before = dt.datetime(2026, 12, 29, 18, 29, 59, tzinfo=dt.UTC)
    at = dt.datetime(2026, 12, 29, 18, 30, 0, tzinfo=dt.UTC)
    label_before, _ = quota.window_bounds("ist_day", before)
    label_at, _ = quota.window_bounds("ist_day", at)
    assert label_before == "2026-12-29"
    assert label_at == "2026-12-30"


def test_day_window_remaining_seconds_end_at_ist_midnight() -> None:
    _label, remaining = quota.window_bounds("ist_day", _at(2026, 12, 29, 23, 59, 30))
    assert remaining == 30
    _label, remaining = quota.window_bounds("ist_day", _at(2026, 12, 29, 0, 0, 0))
    assert remaining == 24 * 3600


def test_fixed_hour_window_is_superseded_and_refused() -> None:
    """Superseded by owner decision (Prompt 19 Batch 19B). TTS and AI feedback use a rolling
    60-minute window (see test_ai_rolling_quota.py). A fixed clock-hour window is not reachable."""
    with pytest.raises(ValueError):
        quota.window_bounds("rolling_hour", _at(2026, 12, 29, 10, 15, 0))


def test_account_key_is_hashed_and_never_contains_the_identifier() -> None:
    account = uuid.UUID("00000000-0000-4000-8000-00000000a001")
    counter, marker = quota.keys_for(POLICY, account=account, op="op", now=NOW)
    assert str(account) not in counter and str(account) not in marker


# --------------------------------------------------------------------------- shared atomic counting


async def test_thirty_per_ist_day_then_refused_with_wait_only(
    quota_redis: Redis,
) -> None:
    account = uuid.uuid4()
    for index in range(30):
        result = await _charge(quota_redis, account, f"op-{index}", NOW)
        assert result.outcome == "charged"
    with pytest.raises(quota.AIRateLimitedError) as refused:
        await _charge(quota_redis, account, "op-31", NOW)
    assert refused.value.http_status == 429
    assert refused.value.code == "AI_RATE_LIMITED"
    # Only the wait time leaves the boundary, never the count or the limit.
    assert set(refused.value.details) == {"retry_after_seconds"}
    assert refused.value.headers["Retry-After"] == str(refused.value.details["retry_after_seconds"])


async def test_quota_resets_at_the_next_ist_midnight(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    late = _at(2026, 12, 29, 23, 59, 0)
    for index in range(30):
        await _charge(quota_redis, account, f"late-{index}", late)
    with pytest.raises(quota.AIRateLimitedError) as refused:
        await _charge(quota_redis, account, "late-31", late)
    assert refused.value.details["retry_after_seconds"] == 60
    # One minute later the IST day has rolled over and the full allowance is available again.
    early = _at(2026, 12, 30, 0, 0, 30)
    assert (await _charge(quota_redis, account, "next-day", early)).outcome == "charged"


async def test_concurrent_charges_never_exceed_the_limit(quota_redis: Redis) -> None:
    """Forty simultaneous admissions on one account: exactly the limit is charged."""
    account = uuid.uuid4()

    async def attempt(index: int) -> str:
        try:
            await _charge(quota_redis, account, f"race-{index}", NOW)
            return "charged"
        except quota.AIRateLimitedError:
            return "refused"

    outcomes = await asyncio.gather(*(attempt(i) for i in range(40)))
    assert outcomes.count("charged") == 30
    assert outcomes.count("refused") == 10
    assert await _counter_value(quota_redis, account, NOW) == 30


async def test_replayed_operation_is_charged_once(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    first = await _charge(quota_redis, account, "same-op", NOW)
    second = await _charge(quota_redis, account, "same-op", NOW)
    assert first.outcome == "charged"
    assert second.outcome == "replayed"
    assert await _counter_value(quota_redis, account, NOW) == 1


async def test_refund_removes_only_the_charge_it_created(quota_redis: Redis) -> None:
    account = uuid.uuid4()
    mine = await _charge(quota_redis, account, "mine", NOW)
    other = await _charge(quota_redis, account, "other", NOW)
    assert await _counter_value(quota_redis, account, NOW) == 2
    forged = quota.Charge(
        counter_key=mine.counter_key,
        marker_key=other.marker_key,
        token="not-the-owner",
        outcome="charged",
    )
    await quota.refund(quota_redis, forged)
    assert await _counter_value(quota_redis, account, NOW) == 2
    await quota.refund(quota_redis, mine)
    assert await _counter_value(quota_redis, account, NOW) == 1
    # Refunding the same charge twice is inert.
    await quota.refund(quota_redis, mine)
    assert await _counter_value(quota_redis, account, NOW) == 1


async def test_accounts_are_isolated(quota_redis: Redis) -> None:
    exhausted, other = uuid.uuid4(), uuid.uuid4()
    for index in range(30):
        await _charge(quota_redis, exhausted, f"e-{index}", NOW)
    with pytest.raises(quota.AIRateLimitedError):
        await _charge(quota_redis, exhausted, "e-31", NOW)
    assert (await _charge(quota_redis, other, "o-1", NOW)).outcome == "charged"


async def test_redis_unavailable_fails_closed_with_no_charge() -> None:
    """A closed port is a real connection failure. It must refuse, not admit."""
    dead = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5)
    try:
        with pytest.raises(AIUnavailableError) as refused:
            await _charge(dead, uuid.uuid4(), "down", NOW)
    finally:
        await dead.aclose()
    assert refused.value.details["reason"] == "quota_store_unavailable"


# ------------------------------------------------------------------ enforcement in the real route


@pytest.fixture
async def quota_env(test_settings: Settings, sessionmaker: Any, truncate_tables: None) -> Any:
    from app.modules.ai import repository
    from app.modules.ai.pricing import sarvam_105b_intro_versions
    from app.modules.reference.seed import run_seed

    from tests.integration.jobs_support import app_settings

    await run_seed(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    employer, first_session = await make_employer(
        sessionmaker, now=NOW - dt.timedelta(days=1), refs=refs
    )
    await grant_ai(sessionmaker, account=employer, now=NOW)
    settings = app_settings(test_settings).model_copy(update={"ai_enabled": True})
    yield {
        "settings": settings,
        "sessionmaker": sessionmaker,
        "employer": employer,
        "first_session": first_session,
    }


class _Clock:
    def __init__(self, at: dt.datetime) -> None:
        self.at = at

    def now(self) -> dt.datetime:
        return self.at

    async def sleep(self, seconds: float) -> None:
        return None


async def test_http_quota_is_shared_across_sessions_of_one_account(
    quota_env: dict[str, Any],
    quota_redis: Redis,
) -> None:
    """Exhaust the account through one session, then call through a second session: refused.

    The counter is keyed by account, so a new session (or a token refresh) does not reset it.
    """
    env = quota_env
    second_session = uuid.uuid4()
    await add_auth_session(env["sessionmaker"], env["employer"], second_session, NOW)
    for index in range(30):
        await _charge(quota_redis, env["employer"], f"http-prefill-{index}", NOW)

    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    app = create_app(env["settings"], clock=_Clock(NOW))
    app.state.llm_provider = provider
    async with app.router.lifespan_context(app), client_for(app) as client:
        resp = await client.post(
            "/api/v1/ai/job-parse",
            json={"text": TEXT},
            headers={
                **headers(env["settings"], env["employer"], second_session, _Clock(NOW)),
                "Idempotency-Key": "quota-http-1",
            },
        )
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "AI_RATE_LIMITED"
    assert int(resp.headers["retry-after"]) >= 1
    # The envelope discloses only the wait time: no limit, count, or quota key is present.
    details = resp.json()["error"].get("details", {})
    assert set(details) <= {"retry_after_seconds"}
    assert 30 not in details.values()
    assert len(provider.calls) == 0
    async with UnitOfWork(env["sessionmaker"]) as uow:
        reservations = await uow.session.scalar(select(func.count()).select_from(AIReservation))
    assert int(reservations or 0) == 0


async def test_consent_refused_before_quota_spends_nothing(
    quota_env: dict[str, Any],
    quota_redis: Redis,
) -> None:
    """The read-only pre-check refuses an unconsented caller before any quota is charged."""
    env = quota_env
    refs = await reference_data(env["sessionmaker"])
    account, _s = await make_employer(env["sessionmaker"], now=NOW, refs=refs)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    with pytest.raises(ConsentRequiredError):
        await parse_job_text(
            env["sessionmaker"],
            gate=ENABLED,
            provider=provider,
            account=account,
            text=TEXT,
            key="precheck-consent-1",
            now=NOW,
            quota_client=quota_redis,
        )
    assert await _counter_value(quota_redis, account, NOW) == 0
    assert len(provider.calls) == 0


async def test_no_attempt_rows_after_quota_refusal(
    quota_env: dict[str, Any],
    quota_redis: Redis,
) -> None:
    """No attempt identity exists for work that the quota refused before admission."""
    env = quota_env
    for index in range(30):
        await _charge(quota_redis, env["employer"], f"prefill-attempt-{index}", NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    with pytest.raises(quota.AIRateLimitedError):
        await parse_job_text(
            env["sessionmaker"],
            gate=ENABLED,
            provider=provider,
            account=env["employer"],
            text=TEXT,
            key="no-attempt-1",
            now=NOW,
            quota_client=quota_redis,
        )
    async with UnitOfWork(env["sessionmaker"]) as uow:
        attempts = await uow.session.scalar(select(func.count()).select_from(AIAttempt))
    assert int(attempts or 0) == 0
    assert len(provider.calls) == 0
