"""Prompt 19 price-version persistence: immutability, non-overlap and fail-closed selection."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.modules.ai import repository
from app.modules.ai.pricing import (
    IST,
    SARVAM_105B_INTRO_EXPIRES_AT,
    Feature,
    PriceConflictError,
    PriceUnavailableError,
    sarvam_105b_intro_versions,
    select_admissible,
)
from sqlalchemy import text

VERIFIED = dt.date(2026, 12, 29)
AT = dt.datetime(2026, 12, 29, 12, 0, tzinfo=IST)


async def _seed(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        for version in sarvam_105b_intro_versions(verified_on=VERIFIED):
            await repository.insert_price_version(uow.session, version)


async def test_intro_versions_persist_and_round_trip_exactly(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed(sessionmaker)
    expected = {v.feature: v for v in sarvam_105b_intro_versions(verified_on=VERIFIED)}
    async with UnitOfWork(sessionmaker) as uow:
        for feature in (Feature.JOB_PARSE, Feature.DISPUTE_SUMMARY):
            stored = await repository.price_versions_for(
                uow.session, provider="sarvam", model="sarvam-105b", feature=feature.value
            )
            assert len(stored) == 1
            got = stored[0]
            want = expected[feature]
            assert got.input_rate_micro_inr == 10_000_000  # ₹10 per 1M input tokens
            assert got.cached_input_rate_micro_inr == 250_000  # ₹0.25 per 1M cached tokens
            assert got.output_rate_micro_inr == 25_000_000  # ₹25 per 1M output tokens
            assert got.expires_at == SARVAM_105B_INTRO_EXPIRES_AT
            assert got.effective_from == want.effective_from
            assert got.source_url == want.source_url
            assert got.verified_on == VERIFIED


async def test_overlapping_version_is_refused_by_the_database(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed(sessionmaker)
    overlap = dataclasses.replace(
        sarvam_105b_intro_versions(verified_on=VERIFIED)[0],
        version_id="overlap",
        effective_from=AT,
        expires_at=AT + dt.timedelta(days=1),
        input_rate_micro_inr=1,
    )
    with pytest.raises(Exception, match="overlapping AI price versions"):
        async with UnitOfWork(sessionmaker) as uow:
            await repository.insert_price_version(uow.session, overlap)


async def test_adjacent_version_is_allowed_because_expiry_is_exclusive(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed(sessionmaker)
    successor = dataclasses.replace(
        sarvam_105b_intro_versions(verified_on=VERIFIED)[0],
        version_id="successor",
        effective_from=SARVAM_105B_INTRO_EXPIRES_AT,
        expires_at=SARVAM_105B_INTRO_EXPIRES_AT + dt.timedelta(days=365),
        input_rate_micro_inr=12_000_000,
    )
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_price_version(uow.session, successor)


async def test_stored_versions_are_immutable(sessionmaker: Any, truncate_tables: None) -> None:
    await _seed(sessionmaker)
    with pytest.raises(Exception, match="AI price versions are immutable"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("UPDATE ai_price_versions SET input_rate_micro_inr = 1"))
    with pytest.raises(Exception, match="AI price versions are immutable"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("DELETE FROM ai_price_versions"))


async def test_selection_fails_closed_at_boundaries(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _seed(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        versions = await repository.price_versions_for(
            uow.session, provider="sarvam", model="sarvam-105b", feature="job_parse"
        )
    chosen = select_admissible(
        versions, provider="sarvam", model="sarvam-105b", feature=Feature.JOB_PARSE, at=AT
    )
    assert chosen.input_rate_micro_inr == 10_000_000
    with pytest.raises(PriceUnavailableError):
        select_admissible(
            versions,
            provider="sarvam",
            model="sarvam-105b",
            feature=Feature.JOB_PARSE,
            at=SARVAM_105B_INTRO_EXPIRES_AT,
        )
    with pytest.raises(PriceUnavailableError):
        select_admissible(
            versions,
            provider="sarvam",
            model="sarvam-105b",
            feature=Feature.TTS,
            at=AT,
        )
    with pytest.raises(PriceConflictError):
        select_admissible(
            versions + versions,
            provider="sarvam",
            model="sarvam-105b",
            feature=Feature.JOB_PARSE,
            at=AT,
        )
