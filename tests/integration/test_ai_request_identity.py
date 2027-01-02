# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Prompt 19 §3: request identity for AI admission, against real PostgreSQL.

These tests call the service directly, so no HTTP idempotency layer is involved. The durable
reservation is the only thing that can prevent duplicate spend.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.ai import AIReservation
from app.modules.ai import repository
from app.modules.ai.gate import AIGate
from app.modules.ai.identity import intent_fingerprint, scoped_reservation_key
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.pricing import IST, sarvam_105b_intro_versions
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage
from sqlalchemy import select

from tests.integration.ai_consent_support import grant_ai, quota_redis, seed_wage_ceiling  # noqa: F401

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000b001")
OTHER = uuid.UUID("00000000-0000-4000-8000-00000000b002")
TEXT = "Need two masons in Bengaluru for tiling work this Friday"
OTHER_TEXT = "Need three masons in Mysuru for tiling work this Friday"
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


async def _prices(sessionmaker: Any) -> None:
    await seed_wage_ceiling(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)


async def _accounts(sessionmaker: Any) -> None:
    """Two active adult accounts with the fixed identifiers used below (consent needs real rows)."""
    from app.core.uow import UnitOfWork as _Uow
    from app.db.models.identity import User

    async with _Uow(sessionmaker) as uow:
        for index, account in enumerate((ACCOUNT, OTHER), start=1):
            uow.session.raw.add(
                User(
                    id=account,
                    phone_e164=f"+919800000{index:03d}",
                    phone_verified_at=NOW,
                    language="en",
                    status="active",
                    adult_eligibility_status="self_declared",
                )
            )
        await uow.session.flush()


async def _reservations(sessionmaker: Any) -> list[AIReservation]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (await uow.session.raw.execute(select(AIReservation))).scalars().all()
    return list(rows)


async def _run(
    sessionmaker: Any,
    provider: Any,
    *,
    account: uuid.UUID,
    key: str,
    text: str,
    quota: Any,
) -> Any:
    try:
        return await parse_job_text(
            sessionmaker,
            gate=ENABLED,
            provider=provider,
            account=account,
            text=text,
            key=key,
            now=NOW,
            quota_client=quota,
        )
    except Exception as exc:  # returned so gather() keeps each branch's outcome
        return exc


async def test_identical_replay_reserves_and_submits_once_without_http(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _prices(sessionmaker)
    await _accounts(sessionmaker)
    await grant_ai(sessionmaker, account=ACCOUNT, now=NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    first = await _run(
        sessionmaker, provider, quota=quota_redis, account=ACCOUNT, key="svc-replay", text=TEXT
    )
    second = await _run(
        sessionmaker, provider, quota=quota_redis, account=ACCOUNT, key="svc-replay", text=TEXT
    )
    assert first.status == "draft"
    assert second.status == "manual_fallback"
    assert second.reason == "replay_not_resubmitted"
    assert second.draft is None  # a replay never leaks the earlier draft
    assert len(provider.calls) == 1
    assert len(await _reservations(sessionmaker)) == 1


async def test_concurrent_same_key_conflicting_requests_submit_at_most_once(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _prices(sessionmaker)
    await _accounts(sessionmaker)
    await grant_ai(sessionmaker, account=ACCOUNT, now=NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    outcomes = await asyncio.gather(
        _run(sessionmaker, provider, quota=quota_redis, account=ACCOUNT, key="svc-race", text=TEXT),
        _run(
            sessionmaker,
            provider,
            quota=quota_redis,
            account=ACCOUNT,
            key="svc-race",
            text=OTHER_TEXT,
        ),
    )
    conflicts = [o for o in outcomes if isinstance(o, Conflict)]
    drafts = [o for o in outcomes if not isinstance(o, BaseException) and o.status == "draft"]
    assert len(provider.calls) == 1, "at most one valid provider submission"
    assert len(conflicts) + len(drafts) == 2
    assert len(conflicts) == 1 and conflicts[0].details["reason"] == "reservation_key_reused"
    assert len(drafts) == 1
    assert len(await _reservations(sessionmaker)) == 1


async def test_different_content_with_identical_estimated_cost_is_not_bound_together(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    """Same account, key, feature, provider, model, attempts and length-based bound."""
    await _prices(sessionmaker)
    await _accounts(sessionmaker)
    await grant_ai(sessionmaker, account=ACCOUNT, now=NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    await _run(
        sessionmaker, provider, quota=quota_redis, account=ACCOUNT, key="svc-cost", text=TEXT
    )
    with pytest.raises(Conflict) as info:
        await parse_job_text(
            sessionmaker,
            gate=ENABLED,
            provider=provider,
            account=ACCOUNT,
            text=OTHER_TEXT,
            key="svc-cost",
            now=NOW,
            quota_client=quota_redis,
        )
    assert info.value.details["reason"] == "reservation_key_reused"
    assert len(provider.calls) == 1


async def test_same_raw_key_for_another_account_is_a_separate_reservation(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _prices(sessionmaker)
    await _accounts(sessionmaker)
    await grant_ai(sessionmaker, account=ACCOUNT, now=NOW)
    await grant_ai(sessionmaker, account=OTHER, now=NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    mine = await _run(
        sessionmaker, provider, quota=quota_redis, account=ACCOUNT, key="svc-shared", text=TEXT
    )
    theirs = await _run(
        sessionmaker, provider, quota=quota_redis, account=OTHER, key="svc-shared", text=TEXT
    )
    assert mine.status == "draft" and theirs.status == "draft"
    assert len(provider.calls) == 2
    keys = {row.reservation_key for row in await _reservations(sessionmaker)}
    assert len(keys) == 2
    # The raw client key is never stored; only the scoped digest is.
    assert "svc-shared" not in keys


async def test_stored_intent_is_the_normalised_request_digest(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _prices(sessionmaker)
    await _accounts(sessionmaker)
    await grant_ai(sessionmaker, account=ACCOUNT, now=NOW)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    await _run(
        sessionmaker, provider, quota=quota_redis, account=ACCOUNT, key="svc-intent", text=TEXT
    )
    (row,) = await _reservations(sessionmaker)
    expected = intent_fingerprint(
        feature="job_parse",
        provider="sarvam",
        model="sarvam-105b",
        resource=None,
        text=TEXT,
        params={"max_output_tokens": 512, "prompt": "job_parse_v2"},
    )
    assert row.intent_fingerprint == expected
    assert row.reservation_key == scoped_reservation_key(
        account=ACCOUNT, feature="job_parse", client_key="svc-intent"
    )
