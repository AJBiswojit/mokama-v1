# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Prompt 19 job-parse flow against deterministic fakes. No provider traffic; no jobs created."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.jobs import Job
from app.modules.ai import repository
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.pricing import IST, sarvam_105b_intro_versions
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage, NotSentError
from sqlalchemy import func, select, text

from tests.integration.ai_consent_support import grant_ai, quota_redis, seed_wage_ceiling  # noqa: F401
from tests.integration.jobs_support import make_employer, reference_data

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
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
USAGE = LLMUsage(input_tokens=300, cached_input_tokens=0, output_tokens=120)
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")


async def _seed(sessionmaker: Any) -> uuid.UUID:
    await seed_wage_ceiling(sessionmaker)
    """Seed price versions and an adult employer who has affirmatively granted AI processing.

    The account is created by the shared factory and its consent is granted through the production
    service, so the job-parse path is exercised against a real, consenting account.
    """
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    return account


async def _counts(sessionmaker: Any) -> dict[str, int]:
    async with UnitOfWork(sessionmaker) as uow:
        reserved_rows = (
            await uow.session.execute(text("SELECT count(*) FROM ai_reservations"))
        ).scalar_one()
        attempts = (
            await uow.session.execute(text("SELECT count(*) FROM ai_attempts"))
        ).scalar_one()
        jobs = (await uow.session.execute(select(func.count()).select_from(Job))).scalar_one()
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
        "reservations": reserved_rows,
        "attempts": attempts,
        "jobs": jobs,
        "committed": int(c[0]),
        "reserved": int(c[1]),
        "unknown": int(c[2]),
    }


async def test_success_returns_draft_commits_actual_and_creates_no_job(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    outcome = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-success",
        now=NOW,
        quota_client=quota_redis,
    )
    assert outcome.status == "draft"
    assert outcome.draft is not None and outcome.draft.trade_text == "mason"
    assert len(provider.calls) == 1
    counts = await _counts(sessionmaker)
    assert counts["jobs"] == 0
    assert counts["attempts"] == 1
    assert counts["reserved"] == 0 and counts["unknown"] == 0
    assert counts["committed"] == 300 * 10 + 120 * 25  # exact: 3 000 + 3 000 micro-INR
    assert counts["committed"] > 0


async def test_invalid_model_output_is_rejected_not_repaired_and_still_charged(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    extra = (
        '{"title": "Mason for two days", "trade_text": "mason", "job_type": "per_day", '
        '"start_date": "2027-01-04", "end_date": "2027-01-05", "start_time": "09:00", '
        '"end_time": "17:00", "workers_needed": 1, "wage_scope": null, '
        '"wage_per_day_rupees": 800, "rate_per_hour_rupees": null, "max_hours": null, '
        '"location_text": {"state": "Odisha", "district": "Khordha", "block": null, '
        '"locality": null}, "description": "Brick and plaster work at the site", '
        '"language_detected": "en", "missing_fields": [], "uncertain_fields": [], '
        '"confidence": 0.9, "approve": true}'
    )
    provider = FakeLLMProvider(LLMResult(text=extra, usage=USAGE))
    outcome = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-invalid",
        now=NOW,
        quota_client=quota_redis,
    )
    assert outcome.status == "manual_fallback"
    assert outcome.reason == "invalid_output"
    assert outcome.draft is None
    counts = await _counts(sessionmaker)
    assert counts["committed"] == 6000  # the provider did run, so the usage is real spend
    assert counts["jobs"] == 0


async def test_unknown_outcome_keeps_reservation_held(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(TimeoutError("read timed out after send"))
    outcome = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-unknown",
        now=NOW,
        quota_client=quota_redis,
    )
    assert outcome.reason == "unknown_outcome"
    counts = await _counts(sessionmaker)
    assert counts["unknown"] > 0
    assert counts["reserved"] == counts["unknown"]
    assert counts["committed"] == 0


async def test_provably_unsent_request_releases_capacity(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(NotSentError("local validation"))
    outcome = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-unsent",
        now=NOW,
        quota_client=quota_redis,
    )
    assert outcome.reason == "not_sent"
    counts = await _counts(sessionmaker)
    assert counts["reserved"] == 0 and counts["unknown"] == 0 and counts["committed"] == 0


async def test_disabled_feature_never_reaches_the_provider(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    off = AIGate.from_settings(ai_enabled=False, ai_disabled_features="")
    with pytest.raises(AIUnavailableError):
        await parse_job_text(
            sessionmaker,
            gate=off,
            provider=provider,
            account=account,
            text=TEXT,
            key="k-off",
            now=NOW,
            quota_client=quota_redis,
        )
    assert provider.calls == []
    assert (await _counts(sessionmaker))["reservations"] == 0


async def test_missing_price_fails_closed_before_any_call(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await seed_wage_ceiling(sessionmaker)
    # Deliberately no price versions: only the account and its consent are created.
    refs = await reference_data(sessionmaker)
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    with pytest.raises(AIUnavailableError) as exc:
        await parse_job_text(
            sessionmaker,
            gate=ENABLED,
            provider=provider,
            account=account,
            text=TEXT,
            key="k-noprice",
            now=NOW,
            quota_client=quota_redis,
        )
    assert exc.value.details["reason"] == "price_unavailable"
    assert provider.calls == []


async def test_phone_number_is_masked_before_the_model_sees_it(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    outcome = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text="Ring 9876543210 for the job",
        key="k-phone",
        now=NOW,
        quota_client=quota_redis,
    )
    assert outcome.status == "draft"
    assert len(provider.calls) == 1
    sent = provider.calls[0]
    assert "9876543210" not in sent
    assert "[phone]" in sent


async def test_replayed_key_is_never_resubmitted(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    first = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-replay",
        now=NOW,
        quota_client=quota_redis,
    )
    second = await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-replay",
        now=NOW,
        quota_client=quota_redis,
    )
    assert first.status == "draft"
    assert second.reason == "replay_not_resubmitted"
    assert len(provider.calls) == 1
    assert (await _counts(sessionmaker))["attempts"] == 1


async def test_settled_money_is_not_reversed_by_later_price_change(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _seed(sessionmaker)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key="k-hist",
        now=NOW,
        quota_client=quota_redis,
    )
    before = await _counts(sessionmaker)
    with pytest.raises(Exception, match="AI price versions are immutable"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("DELETE FROM ai_price_versions"))
    after = await _counts(sessionmaker)
    assert after["committed"] == before["committed"]
