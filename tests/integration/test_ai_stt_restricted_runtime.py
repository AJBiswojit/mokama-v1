"""Prompt 19 Batch 19C-1 section 6: STT lifecycle and privileges under the real ``mokama_app`` role.

The service runs on an engine that authenticates as ``mokama_app`` (the production runtime role).
The owner connection only seeds fixtures and sets a throwaway password. Each denial is asserted
in its own transaction, because a PostgreSQL error aborts the transaction it occurs in.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from app.core.uow import UnitOfWork
from app.modules.ai import budget
from app.modules.ai.price_provisioning import provision_catalogue
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.test_ai_stt_service import (
    NOW,
    ONE_SECOND_COST,
    RESERVED_BOUND,
    Script,
    _account,
    _ok,
    _provider,
    _run,
    _state,
)
from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration

# ruff: noqa: F811


async def _provision(sessionmaker: Any) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        await provision_catalogue(
            uow.session,
            catalogue="sarvam-saaras-v4-stt-payg",
            verified_on=dt.date(2026, 12, 29),
            now=NOW,
            reason="Synthetic restricted-runtime fixture provenance",
        )


async def _denied(engine: Any, statement: str) -> None:
    """Assert a single statement is refused by privilege, in its own transaction."""
    with pytest.raises(DBAPIError, match="permission denied"):
        async with engine.begin() as connection:
            await connection.execute(text(statement))


async def test_stt_lifecycle_and_privilege_boundaries_under_mokama_app(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any, test_database_url: str
) -> None:
    await _provision(sessionmaker)
    account = await _account(sessionmaker)
    owner_engine, runtime_engine, _password = await _runtime_engine(test_database_url)
    try:
        runtime = async_sessionmaker(runtime_engine, expire_on_commit=False)

        # Identity: the connection really is the restricted runtime role.
        async with runtime_engine.connect() as connection:
            row = (await connection.execute(text("SELECT current_user, session_user"))).one()
        assert row[0] == "mokama_app" and row[1] == "mokama_app"

        # Confirmed success: consent lookup, price resolution, reservation, attempt, submission,
        # settlement, all as the runtime role.
        script = Script(lambda _r: _ok())
        outcome = await _run(
            runtime, quota_redis, _provider(script), account=account, key="rt-success"
        )
        assert outcome.status == "transcript" and len(script.requests) == 1
        state = await _state(sessionmaker)
        assert state["reservations"] == ["committed"]
        assert state["committed"] == ONE_SECOND_COST

        # UNKNOWN accounting: a read timeout after submission keeps the worst-case reservation.
        def timeout(_r: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("synthetic read timeout", request=_r)

        unknown_script = Script(timeout)
        unknown = await _run(
            runtime, quota_redis, _provider(unknown_script), account=account, key="rt-unknown"
        )
        assert unknown.reason == "unknown_outcome"
        state = await _state(sessionmaker)
        assert "unknown" in state["reservations"]
        assert state["unknown"] == RESERVED_BOUND

        # Recovery through the authorised mechanism, as the runtime role: an in-flight attempt
        # that never reported back expires to UNKNOWN. It is never released as unsent.
        await _recover_in_flight_as_runtime(runtime, quota_redis, account)
        recovered = await _state(sessionmaker)
        assert recovered["attempts"].count("unknown") == 2  # both earlier attempts stay UNKNOWN
        assert "submitting" not in recovered["attempts"]
        assert recovered["committed"] == ONE_SECOND_COST  # recovery never settles or releases
        # The confirmed reservation stays committed. Both exposures stay UNKNOWN at full bound.
        assert sorted(recovered["reservations"]) == ["committed", "unknown", "unknown"]
        assert recovered["unknown"] == 2 * RESERVED_BOUND

        # Privilege boundaries. Each statement is refused in its own transaction.
        await _denied(
            runtime_engine,
            "INSERT INTO ai_price_versions (provider, model, feature, billing_unit, currency, "
            "effective_from, verified_on, source_url, rate_micro_inr) VALUES ('sarvam', 'x', "
            "'stt', 'per_minute', 'INR', now(), CURRENT_DATE, 'https://x.example', 1)",
        )
        await _denied(runtime_engine, "UPDATE ai_price_versions SET rate_micro_inr = 1")
        await _denied(runtime_engine, "DELETE FROM ai_price_versions")
        await _denied(runtime_engine, "DELETE FROM ai_attempts")
        await _denied(runtime_engine, "DELETE FROM ai_reservations")
        await _denied(runtime_engine, "UPDATE ai_reservations SET reserved_micro_inr = 1")
        await _denied(
            runtime_engine, "UPDATE ai_reservations SET price_version_id = gen_random_uuid()"
        )
        await _denied(runtime_engine, "UPDATE ai_budget_counters SET limit_micro_inr = 999999999")
        await _denied(runtime_engine, "UPDATE ai_attempts SET request_fingerprint = 'forged'")
        await _denied(runtime_engine, "UPDATE ai_attempts SET reservation_id = gen_random_uuid()")

        # The runtime's own accounting still succeeds on the granted columns (no over-denial).
        async with runtime_engine.begin() as connection:
            await connection.execute(
                text("UPDATE ai_budget_counters SET updated_at = now() WHERE scope = 'stt'")
            )
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()


async def _recover_in_flight_as_runtime(runtime: Any, quota_redis: Any, account: Any) -> None:
    """Create a submitting attempt as the runtime role, then expire it as the runtime role."""

    async def crash() -> None:
        raise RuntimeError("synthetic crash after the attempt was recorded")

    with pytest.raises(RuntimeError):
        await _run(
            runtime,
            quota_redis,
            _provider(Script(lambda _r: _ok())),
            account=account,
            key="rt-inflight",
            after_authorisation=crash,
        )
    later = NOW + dt.timedelta(hours=1)
    async with UnitOfWork(runtime) as uow:
        attempt_id = await uow.session.scalar(
            text("SELECT id FROM ai_attempts WHERE state = 'submitting'")
        )
    assert attempt_id is not None
    async with UnitOfWork(runtime) as uow:
        await budget.expire_inflight_attempt(
            uow.session,
            attempt_id=attempt_id,
            now=later,
            ttl=dt.timedelta(minutes=10),
        )
