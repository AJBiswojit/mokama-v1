# ruff: noqa: F811  (fixtures are requested by name; the import registers them)
"""Prompt 19 Batch 19C-1 section 2: durable STT price-version lifecycle (evidence A-G).

Real PostgreSQL (migrated, fresh), real Redis, the operator provisioning path, and the real STT
admission flow. The Sarvam boundary is a scripted MockTransport. Nothing calls Sarvam.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest
from app.core.errors import AppError
from app.core.uow import UnitOfWork
from app.modules.ai import repository
from app.modules.ai.price_provisioning import provision_catalogue
from app.modules.ai.pricing import (
    IST,
    PriceConflictError,
    PriceUnavailableError,
    PriceVersion,
    PriceVersionInvalidError,
    select_admissible,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker as _async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.test_ai_stt_service import (
    NOW,
    Script,
    _account,
    _ok,
    _provider,
    _run,
    _state,
)

pytestmark = pytest.mark.integration

CATALOGUE = "sarvam-saaras-v4-stt-payg"
VERIFIED = dt.date(2026, 12, 29)
REASON = "Reviewed official Sarvam pricing page (synthetic test provenance)"
PRICE_COUNT = text("SELECT count(*) FROM ai_price_versions WHERE model = 'saaras:v4'")


async def _provision(sessionmaker: Any, *, verified_on: dt.date = VERIFIED) -> list[dict[str, str]]:
    async with UnitOfWork(sessionmaker) as uow:
        return await provision_catalogue(
            uow.session, catalogue=CATALOGUE, verified_on=verified_on, now=NOW, reason=REASON
        )


async def _count(sessionmaker: Any) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        return int(await uow.session.scalar(PRICE_COUNT) or 0)


def _stt_version(**overrides: Any) -> PriceVersion:
    base = sarvam_base()
    return dataclasses.replace(base, **overrides)


def sarvam_base() -> PriceVersion:
    from app.modules.ai.pricing import sarvam_saaras_v4_stt_versions

    return sarvam_saaras_v4_stt_versions(verified_on=VERIFIED)[0]


# A. Missing price refuses admission with zero wire calls --------------------------------------


async def test_a_missing_stt_price_refuses_with_zero_wire_calls(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _account(sessionmaker)
    assert await _count(sessionmaker) == 0
    script = Script(lambda _r: _ok())
    with pytest.raises(AppError) as caught:
        await _run(sessionmaker, quota_redis, _provider(script), account=account, key="a-1")
    assert caught.value.details["reason"] == "price_unavailable"
    assert script.requests == []
    state = await _state(sessionmaker)
    assert state["reservations"] == [] and state["attempts"] == []


# B. Valid persisted and authorised price permits admission ------------------------------------


async def test_b_provisioned_price_permits_admission_and_is_bound_to_the_reservation(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _account(sessionmaker)
    first = await _provision(sessionmaker)
    assert [row["state"] for row in first] == ["provisioned"]
    script = Script(lambda _r: _ok())
    outcome = await _run(sessionmaker, quota_redis, _provider(script), account=account, key="b-1")
    assert outcome.status == "transcript"
    assert len(script.requests) == 1
    async with UnitOfWork(sessionmaker) as uow:
        price_id = await uow.session.scalar(
            text("SELECT price_version_id FROM ai_reservations LIMIT 1")
        )
    assert str(price_id) == first[0]["price_version_id"]


# C. Future, expired and invalid prices refuse ---------------------------------------------------


async def test_c_future_effective_price_is_not_admissible_before_its_start(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _provision(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        versions = await repository.price_versions_for(
            uow.session, provider="sarvam", model="saaras:v4", feature="stt"
        )
    before = dt.datetime(2026, 12, 28, 23, 59, tzinfo=IST)
    with pytest.raises(PriceUnavailableError):
        select_admissible(
            versions, provider="sarvam", model="saaras:v4", feature=_feature(), at=before
        )


async def test_c_expired_price_is_refused_and_the_expiry_is_exclusive(
    sessionmaker: Any, truncate_tables: None
) -> None:
    expiring = _stt_version(
        version_id="expiring",
        expires_at=dt.datetime(2027, 1, 15, tzinfo=IST),
        verified_on=VERIFIED,
    )
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_price_version(uow.session, expiring)
    async with UnitOfWork(sessionmaker) as uow:
        versions = await repository.price_versions_for(
            uow.session, provider="sarvam", model="saaras:v4", feature="stt"
        )
    at_expiry = dt.datetime(2027, 1, 15, 0, 0, tzinfo=IST)
    with pytest.raises(PriceUnavailableError):
        select_admissible(
            versions, provider="sarvam", model="saaras:v4", feature=_feature(), at=at_expiry
        )


async def test_c_invalid_or_future_verification_is_refused_before_any_write(
    sessionmaker: Any, truncate_tables: None
) -> None:
    with pytest.raises(PriceVersionInvalidError):
        await _provision(sessionmaker, verified_on=dt.date(2027, 1, 1))  # verified in the future
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(source_url="http://insecure.example")  # not https, refused at construction
    with pytest.raises(PriceVersionInvalidError):
        _stt_version(rate_micro_inr=-1)
    assert await _count(sessionmaker) == 0


# D. Concurrent activation cannot create overlapping prices -----------------------------------


async def test_d_concurrent_overlapping_versions_yield_exactly_one_row(
    sessionmaker: Any, truncate_tables: None
) -> None:
    import asyncio

    base = sarvam_base()
    first = dataclasses.replace(base, version_id="d-a", rate_micro_inr=490_000)
    second = dataclasses.replace(
        base,
        version_id="d-b",
        effective_from=base.effective_from + dt.timedelta(hours=1),
        rate_micro_inr=600_000,
    )

    async def insert(version: PriceVersion) -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await repository.insert_price_version(uow.session, version)
            return "inserted"
        except PriceConflictError:
            return "refused"
        except Exception as exc:  # the database trigger raises through SQLAlchemy
            return f"refused:{type(exc).__name__}"

    results = await asyncio.gather(insert(first), insert(second))
    assert sorted(r.split(":")[0] for r in results) == ["inserted", "refused"]
    assert await _count(sessionmaker) == 1


async def test_d_concurrent_identical_provisioning_never_duplicates(
    sessionmaker: Any, truncate_tables: None
) -> None:
    import asyncio

    outcomes = await asyncio.gather(
        _provision_or_refusal(sessionmaker), _provision_or_refusal(sessionmaker)
    )
    assert "provisioned" in outcomes  # at least one winner
    assert all(o in {"provisioned", "unchanged", "refused"} for o in outcomes)
    assert await _count(sessionmaker) == 1


async def _provision_or_refusal(sessionmaker: Any) -> str:
    try:
        rows = await _provision(sessionmaker)
    except PriceConflictError:
        return "refused"
    return rows[0]["state"]


# E. Historical attempts keep their original price version ------------------------------------


async def test_e_history_keeps_the_original_price_after_a_successor_is_recorded(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    account = await _account(sessionmaker)
    base = sarvam_base()
    v1 = dataclasses.replace(
        base,
        version_id="e-1",
        expires_at=dt.datetime(2027, 1, 15, tzinfo=IST),
        rate_micro_inr=490_000,
    )
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_price_version(uow.session, v1)
    script = Script(lambda _r: _ok())
    outcome = await _run(sessionmaker, quota_redis, _provider(script), account=account, key="e-1")
    assert outcome.status == "transcript"
    async with UnitOfWork(sessionmaker) as uow:
        v1_id = await uow.session.scalar(
            text("SELECT price_version_id FROM ai_reservations LIMIT 1")
        )
    v2 = dataclasses.replace(
        base,
        version_id="e-2",
        effective_from=dt.datetime(2027, 1, 15, tzinfo=IST),
        rate_micro_inr=900_000,
    )
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_price_version(uow.session, v2)
    async with UnitOfWork(sessionmaker) as uow:
        kept = await repository.price_row(uow.session, v1_id)
    assert kept.rate_micro_inr == 490_000
    assert kept.expires_at == dt.datetime(2027, 1, 15, tzinfo=IST)


# F. Repeated provisioning cannot silently overwrite history ------------------------------------


async def test_f_identical_reprovisioning_is_unchanged_and_creates_nothing(
    sessionmaker: Any, truncate_tables: None
) -> None:
    first = await _provision(sessionmaker)
    again = await _provision(sessionmaker)
    assert [r["state"] for r in again] == ["unchanged"]
    assert again[0]["price_version_id"] == first[0]["price_version_id"]
    assert await _count(sessionmaker) == 1


async def test_f_database_refuses_a_second_version_for_the_same_window(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from sqlalchemy.exc import IntegrityError

    await _provision(sessionmaker)
    changed = dataclasses.replace(sarvam_base(), rate_micro_inr=999_000)
    with pytest.raises(IntegrityError):
        async with UnitOfWork(sessionmaker) as uow:
            await repository.insert_price_version(uow.session, changed)
    assert await _count(sessionmaker) == 1


async def test_f_provisioning_refuses_a_different_rate_for_the_same_start(
    sessionmaker: Any, truncate_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.ai import price_provisioning

    await _provision(sessionmaker)
    changed = [dataclasses.replace(sarvam_base(), rate_micro_inr=999_000)]
    monkeypatch.setitem(price_provisioning.CATALOGUES, CATALOGUE, lambda *, verified_on: changed)
    with pytest.raises(PriceConflictError, match="price_history_immutable"):
        await _provision(sessionmaker)
    assert await _count(sessionmaker) == 1


async def test_f_stored_price_rows_cannot_be_updated_or_deleted(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _provision(sessionmaker)
    with pytest.raises(Exception, match="immutable"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text("UPDATE ai_price_versions SET rate_micro_inr = 1 WHERE model = 'saaras:v4'")
            )
    with pytest.raises(Exception, match="immutable"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(text("DELETE FROM ai_price_versions"))
    assert await _count(sessionmaker) == 1


async def test_provisioning_writes_one_audit_record_per_new_version(
    sessionmaker: Any, truncate_tables: None
) -> None:
    await _provision(sessionmaker)
    await _provision(sessionmaker)  # unchanged: no second audit record
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            await uow.session.execute(
                text(
                    "SELECT action, reason FROM audit_log "
                    "WHERE action = 'ai.price_version.provisioned'"
                )
            )
        ).all()
    assert len(rows) == 1 and rows[0].reason == REASON


async def test_unknown_catalogue_and_blank_reason_are_refused(
    sessionmaker: Any, truncate_tables: None
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(PriceVersionInvalidError):
            await provision_catalogue(
                uow.session, catalogue="free-form", verified_on=VERIFIED, now=NOW, reason=REASON
            )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(PriceVersionInvalidError):
            await provision_catalogue(
                uow.session, catalogue=CATALOGUE, verified_on=VERIFIED, now=NOW, reason="  "
            )
    assert await _count(sessionmaker) == 0


# G. A process restart does not lose pricing availability ---------------------------------------


async def test_g_persisted_price_survives_a_new_engine_and_admission_still_succeeds(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, test_database_url: str
) -> None:
    account = await _account(sessionmaker)
    await _provision(sessionmaker)
    # A new engine and session factory stand in for a restarted process.
    fresh_engine = create_async_engine(test_database_url)
    try:
        fresh = _async_sessionmaker(fresh_engine, expire_on_commit=False)
        script = Script(lambda _r: _ok())
        outcome = await _run(
            fresh, quota_redis, _provider(script), account=account, key="g-restart"
        )
        assert outcome.status == "transcript"
        assert len(script.requests) == 1
    finally:
        await fresh_engine.dispose()


def _feature() -> Any:
    from app.modules.ai.pricing import Feature

    return Feature.STT
