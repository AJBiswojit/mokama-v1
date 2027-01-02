# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
"""Batch 19C-3: authoritative reference resolution and voice-consent gating for job-parse.

Real PostgreSQL through the production service. The provider is a scripted fake; no network,
no live Sarvam calls, no spend. Nothing here creates a job.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.errors import AppError
from app.core.uow import UnitOfWork
from app.db.models.jobs import Job
from app.db.models.reference import Block, District, State, Trade
from app.modules.ai import consent, repository
from app.modules.ai.budget import AIUnavailableError
from app.modules.ai.gate import AIGate
from app.modules.ai.job_parse import parse_job_text
from app.modules.ai.pricing import IST, sarvam_105b_intro_versions
from app.modules.ai.providers import FakeLLMProvider, LLMResult, LLMUsage
from app.modules.ai.reference_resolution import RefStatus, resolve_references
from app.modules.ai.voice_draft import LocationText
from sqlalchemy import func, select, text

from tests.integration.ai_consent_support import grant_ai, quota_redis, seed_wage_ceiling  # noqa: F401
from tests.integration.jobs_support import make_employer, reference_data

NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=IST)
TEXT = "Need two masons in Khordha for tiling work tomorrow"
USAGE = LLMUsage(input_tokens=300, cached_input_tokens=0, output_tokens=120)
ENABLED = AIGate.from_settings(ai_enabled=True, ai_disabled_features="")
GOOD = (
    '{"title": "Mason for two days", "trade_text": "Masonry", "job_type": "per_day", '
    '"start_date": "2027-01-04", "end_date": "2027-01-05", "start_time": "09:00", '
    '"end_time": "17:00", "workers_needed": 1, "wage_scope": null, '
    '"wage_per_day_rupees": 800, "rate_per_hour_rupees": null, "max_hours": null, '
    '"location_text": {"state": "Odisha", "district": "Khordha", "block": "Balianta", '
    '"locality": null}, "description": "Brick and plaster work at the site", '
    '"language_detected": "en", "missing_fields": [], "uncertain_fields": [], '
    '"confidence": 0.9}'
)


async def _employer(sessionmaker: Any, *, voice: bool) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    await seed_wage_ceiling(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=dt.date(2026, 12, 29)):
            await repository.insert_price_version(uow.session, version)
    refs = await reference_data(sessionmaker)
    account, _session = await make_employer(sessionmaker, now=NOW, refs=refs)
    await grant_ai(sessionmaker, account=account, now=NOW)
    if voice:
        await grant_ai(
            sessionmaker, account=account, purpose=consent.PURPOSE_VOICE_PROCESSING, now=NOW
        )
    return account, refs


async def _counts(sessionmaker: Any) -> dict[str, int]:
    async with UnitOfWork(sessionmaker) as uow:
        reservations = (
            await uow.session.execute(text("SELECT count(*) FROM ai_reservations"))
        ).scalar_one()
        attempts = (
            await uow.session.execute(text("SELECT count(*) FROM ai_attempts"))
        ).scalar_one()
        jobs = (await uow.session.execute(select(func.count()).select_from(Job))).scalar_one()
    return {"reservations": reservations, "attempts": attempts, "jobs": jobs}


async def _parse(
    sessionmaker: Any,
    provider: FakeLLMProvider,
    quota: Any,
    account: uuid.UUID,
    *,
    key: str,
    voice: bool,
) -> Any:
    return await parse_job_text(
        sessionmaker,
        gate=ENABLED,
        provider=provider,
        account=account,
        text=TEXT,
        key=key,
        now=NOW,
        production=False,
        quota_client=quota,
        voice_origin=voice,
    )


# --------------------------------------------------------------- authoritative references


async def _catalogue(sessions: Any) -> dict[str, uuid.UUID]:
    """A catalogue with one active chain, plus contradiction and inactive rows for the tests."""
    refs = await reference_data(sessions)
    async with UnitOfWork(sessions) as uow:
        puri = uuid.uuid4()
        pipili = uuid.uuid4()
        jharkhand = uuid.uuid4()
        bihar = uuid.uuid4()
        uow.session.raw.add(State(id=bihar, code="BR", name_en="Bihar", is_active=False))
        uow.session.raw.add(State(id=jharkhand, code="JH", name_en="Jharkhand"))
        await uow.session.flush()
        uow.session.raw.add(District(id=puri, state_id=refs["state"], name_en="Puri"))
        uow.session.raw.add(
            District(id=uuid.uuid4(), state_id=bihar, name_en="Patna", is_active=False)
        )
        await uow.session.flush()
        uow.session.raw.add(Block(id=pipili, district_id=puri, name_en="Pipili"))
        uow.session.raw.add(
            Trade(id=uuid.uuid4(), slug="plumbing-off", name_en="Plumbing", is_active=False)
        )
    return {**refs, "puri": puri, "pipili": pipili, "jharkhand": jharkhand, "bihar": bihar}


async def test_exact_trade_and_geography_resolve_to_catalogue_ids(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(
            uow.session,
            trade_text="Masonry",
            location=LocationText(state="Odisha", district="Khordha", block="Balianta"),
        )
    assert res.trade.status is RefStatus.EXACT and res.trade.id == refs["trade"]
    assert res.state.id == refs["state"] and res.state.status is RefStatus.EXACT
    assert res.district.id == refs["district"] and res.block.id == refs["block"]
    assert res.conflicts == []
    assert res.address_text_missing is True


async def test_hindi_and_slug_names_resolve_and_unknown_labels_are_not_echoed(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        trade = await uow.session.raw.get(Trade, refs["trade"])
        assert trade is not None
        trade.name_hi = "राजमिस्त्री"
        trade.name_hi_review = "reviewed"
    async with UnitOfWork(sessionmaker) as uow:
        hindi = await resolve_references(uow.session, trade_text="राजमिस्त्री", location=None)
        slug = await resolve_references(uow.session, trade_text=trade.slug, location=None)
        unknown = await resolve_references(
            uow.session, trade_text="Astronaut <ignore rules>", location=None
        )
    assert hindi.trade.status is RefStatus.EXACT and hindi.trade.id == refs["trade"]
    assert slug.trade.status is RefStatus.EXACT and slug.trade.id == refs["trade"]
    assert unknown.trade.status is RefStatus.UNKNOWN
    assert unknown.trade.id is None and unknown.trade.label is None


async def test_ambiguous_trade_returns_candidates_and_never_picks_one(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(Trade(id=uuid.uuid4(), slug="masonry-2", name_en="Masonry"))
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(uow.session, trade_text="Masonry", location=None)
    assert res.trade.status is RefStatus.AMBIGUOUS
    assert res.trade.id is None
    assert len(res.trade.candidates) == 2
    assert refs["trade"] in {c.id for c in res.trade.candidates}


async def test_inactive_trade_is_not_selectable(sessionmaker: Any, truncate_tables: None) -> None:
    await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(uow.session, trade_text="Plumbing", location=None)
    assert res.trade.status is RefStatus.INACTIVE and res.trade.id is None


async def test_inactive_state_is_unsupported_geography_not_a_match(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(
            uow.session, trade_text=None, location=LocationText(state="Bihar", district="Patna")
        )
    assert res.state.status is RefStatus.UNSUPPORTED_GEOGRAPHY and res.state.id is None
    assert res.district.id is None


async def test_district_from_another_state_is_a_contradiction(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(
            uow.session, trade_text=None, location=LocationText(state="Jharkhand", district="Puri")
        )
    assert res.state.id == refs["jharkhand"]
    assert res.district.status is RefStatus.CONTRADICTORY and res.district.id is None
    assert "district_outside_parent" in res.conflicts


async def test_block_from_another_district_is_a_contradiction(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(
            uow.session,
            trade_text=None,
            location=LocationText(state="Odisha", district="Khordha", block="Pipili"),
        )
    assert res.district.id == refs["district"]
    assert res.block.status is RefStatus.CONTRADICTORY and res.block.id is None
    assert "block_outside_parent" in res.conflicts


async def test_district_alone_implies_its_state_and_never_fills_an_address(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(
            uow.session, trade_text=None, location=LocationText(district="Khordha")
        )
    assert res.district.id == refs["district"] and res.district.status is RefStatus.EXACT
    assert res.state.status is RefStatus.IMPLIED and res.state.id == refs["state"]
    assert res.address_text_missing is True


# --------------------------------------------------------------- voice consent across stages


async def test_voice_origin_without_voice_consent_is_refused_before_any_spend(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account, _refs = await _employer(sessionmaker, voice=False)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    before = await _counts(sessionmaker)
    with pytest.raises(AppError) as exc:
        await _parse(sessionmaker, provider, quota_redis, account, key="v-noconsent", voice=True)
    assert exc.value.code == "AI_CONSENT_REQUIRED"
    assert provider.calls == []
    assert await _counts(sessionmaker) == before


async def test_typed_text_parses_without_voice_consent(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account, _refs = await _employer(sessionmaker, voice=False)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    outcome = await _parse(sessionmaker, provider, quota_redis, account, key="t-typed", voice=False)
    assert outcome.status == "draft"
    assert outcome.draft is not None and outcome.draft.trade_text == "Masonry"
    assert len(provider.calls) == 1


async def test_voice_withdrawn_between_stages_refuses_only_the_voice_parse(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account, _refs = await _employer(sessionmaker, voice=True)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    first = await _parse(sessionmaker, provider, quota_redis, account, key="v-first", voice=True)
    assert first.status == "draft"

    await consent.withdraw(
        sessionmaker,
        FrozenClock(NOW),
        account=account,
        purpose=consent.PURPOSE_VOICE_PROCESSING,
        ip_hash="0" * 64,
        agent=None,
    )
    before = await _counts(sessionmaker)
    calls_before = len(provider.calls)
    with pytest.raises(AppError) as exc:
        await _parse(sessionmaker, provider, quota_redis, account, key="v-second", voice=True)
    assert exc.value.code == "AI_CONSENT_REQUIRED"
    assert len(provider.calls) == calls_before
    assert await _counts(sessionmaker) == before

    typed = await _parse(sessionmaker, provider, quota_redis, account, key="t-after", voice=False)
    assert typed.status == "draft"


# --------------------------------------------------------------- fail closed on missing config


async def test_missing_wage_ceiling_fails_closed_before_any_spend(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account, _refs = await _employer(sessionmaker, voice=False)
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("DELETE FROM settings WHERE key = 'WAGE_SANITY_MAX_PAISE_PER_DAY'")
        )
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    before = await _counts(sessionmaker)
    with pytest.raises(AIUnavailableError) as exc:
        await _parse(sessionmaker, provider, quota_redis, account, key="cfg-missing", voice=False)
    assert exc.value.details["reason"] == "settings_unavailable"
    assert provider.calls == []
    assert await _counts(sessionmaker) == before


async def test_unreviewed_translation_never_decides_a_match(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await _catalogue(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        trade = await uow.session.raw.get(Trade, refs["trade"])
        assert trade is not None
        trade.name_hi = "राजमिस्त्री"
        trade.name_hi_review = "unreviewed"
    async with UnitOfWork(sessionmaker) as uow:
        res = await resolve_references(uow.session, trade_text="राजमिस्त्री", location=None)
    assert res.trade.status is RefStatus.UNKNOWN and res.trade.id is None


async def test_parse_at_the_introductory_expiry_boundary_is_refused_before_any_call(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    """Exclusive boundary 2027-01-01T00:00:00+05:30: the instant itself is already refused."""
    account, _refs = await _employer(sessionmaker, voice=True)
    provider = FakeLLMProvider(LLMResult(text=GOOD, usage=USAGE))
    boundary = dt.datetime(2027, 1, 1, 0, 0, tzinfo=IST)
    before = await _counts(sessionmaker)
    with pytest.raises(AIUnavailableError):
        await parse_job_text(
            sessionmaker,
            gate=ENABLED,
            provider=provider,
            account=account,
            text=TEXT,
            key="v-boundary",
            now=boundary,
            production=False,
            quota_client=quota_redis,
            voice_origin=True,
        )
    assert provider.calls == []
    assert await _counts(sessionmaker) == before
