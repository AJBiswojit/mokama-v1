"""Prompt 19, Batch 19C-2 closure: TTS lifecycle and privileges under the real ``mokama_app`` role.

The TTS service runs on an engine that authenticates as ``mokama_app`` (the production runtime
role). The owner connection only seeds fixtures and reads back state. Each denial is asserted in
its own transaction, because a PostgreSQL error aborts the transaction it occurs in. Errors are
matched on their exact cause: a privilege refusal ("permission denied") or a trigger refusal
(a retention or identity rule), so a generic failure cannot pass as a privilege check.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.uow import UnitOfWork
from app.modules.ai import consent, tts, tts_cache
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError
from app.modules.users.storage import LocalStorage
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.integration.ai_consent_support import quota_redis  # noqa: F401  (pytest fixture)
from tests.integration.requests_support import reference_data
from tests.integration.test_ai_tts_service import (
    ENABLED,
    GLOBAL_LEASE_KEY,
    NOW,
    SECRET,
    TTS_BREAKER_KEY,
    FakeTts,
    _account,
    _notification,
    _rows,
    _seed_price,
)
from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration

LATER = NOW + dt.timedelta(hours=1)


async def _synth(
    runtime: Any,
    quota_redis: Any,
    storage: LocalStorage,
    provider: FakeTts,
    account: Any,
    note: Any,
    *,
    key: str,
    now: dt.datetime,
) -> tts.TtsOutcome:
    return await tts.synthesize_notification(
        runtime,
        gate=ENABLED,
        provider=provider,
        storage=storage,
        account=account,
        notification_id=note,
        key=key,
        now=now,
        cache_secret=SECRET,
        production=False,
        quota_client=quota_redis,
        clock=lambda: now,
    )


async def _refused(engine: Any, statement: str, match: str) -> None:
    """Assert one statement is refused with ``match`` in its own transaction."""
    with pytest.raises(DBAPIError, match=match):
        async with engine.begin() as connection:
            await connection.execute(text(statement))


async def test_tts_lifecycle_and_privilege_boundaries_under_mokama_app(
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Any,
    test_database_url: str,
    tmp_path: Any,
) -> None:
    await quota_redis.delete(TTS_BREAKER_KEY, GLOBAL_LEASE_KEY)
    refs = await reference_data(sessionmaker)
    await _seed_price(sessionmaker)
    owner = await _account(sessionmaker, refs)
    note = await _notification(sessionmaker, user=owner)
    other_note = await _notification(sessionmaker, user=owner)
    storage = LocalStorage(SECRET.decode(), tmp_path / "private")
    owner_engine, runtime_engine, _password = await _runtime_engine(test_database_url)
    try:
        runtime = async_sessionmaker(runtime_engine, expire_on_commit=False)

        # Identity: the connection really is the restricted runtime role.
        async with runtime_engine.connect() as connection:
            identity = (await connection.execute(text("SELECT current_user, session_user"))).one()
        assert identity[0] == "mokama_app" and identity[1] == "mokama_app"

        # Resolution, consent lookup, price lookup, reservation, attempt, submission, settlement
        # and publication (pending -> active, which writes the 0015 retention columns).
        provider = FakeTts()
        generated = await _synth(
            runtime, quota_redis, storage, provider, owner, note, key="rt-gen", now=NOW
        )
        assert generated.status == "audio" and generated.cache == "generated"
        assert len(provider.calls) == 1
        published = (await _rows(sessionmaker))[0]
        assert published["status"] == "active"
        assert published["expires_at"] == NOW + dt.timedelta(days=30)

        # Cache hit as the runtime role: no provider submission.
        hit = await _synth(
            runtime,
            quota_redis,
            storage,
            provider,
            owner,
            note,
            key="rt-hit",
            now=NOW + dt.timedelta(minutes=1),
        )
        assert hit.cache == "hit" and len(provider.calls) == 1

        # UNKNOWN handling: a read timeout after submission keeps the worst-case exposure.
        unknown_provider = FakeTts(error=ProviderFailureError(FailureKind.READ_TIMEOUT))
        unknown = await _synth(
            runtime,
            quota_redis,
            storage,
            unknown_provider,
            owner,
            other_note,
            key="rt-unknown",
            now=NOW + dt.timedelta(minutes=2),
        )
        assert unknown.status == "fallback" and unknown.reason == "unknown_outcome"
        async with UnitOfWork(sessionmaker) as uow:
            unknown_states = (
                (await uow.session.execute(text("SELECT state FROM ai_reservations")))
                .scalars()
                .all()
            )
        assert "unknown" in unknown_states

        # Consent withdrawal as the runtime role: immediate invalidation of the audio.
        await consent.withdraw(
            runtime,
            FrozenClock(LATER),
            account=owner,
            purpose=consent.PURPOSE_VOICE_PROCESSING,
            ip_hash="0" * 64,
            agent="synthetic-test-agent",
        )
        withdrawn = [r for r in await _rows(sessionmaker) if r["status"] == "invalidated"]
        assert any(r["invalidation_reason"] == "consent_withdrawn" for r in withdrawn)

        # Scheduled cleanup as the runtime role deletes the invalidated object.
        swept = await tts_cache.sweep_once(runtime, storage, now=LATER + dt.timedelta(hours=1))
        assert swept["deleted"] >= 1
        assert any(r["deletion_state"] == "deleted" for r in await _rows(sessionmaker))

        # Privilege boundaries. Each statement is refused in its own transaction, by its cause.
        await _refused(runtime_engine, "DELETE FROM ai_tts_audio", "permission denied")
        await _refused(
            runtime_engine,
            "UPDATE ai_tts_audio SET cache_digest = repeat('c', 64)",
            "permission denied",
        )
        await _refused(
            runtime_engine,
            "UPDATE ai_tts_audio SET expires_at = expires_at + interval '1 day'",
            "retention instant is immutable",
        )
        await _refused(
            runtime_engine,
            "UPDATE ai_tts_audio SET generated_at = now()",
            "retention instant is immutable",
        )
        await _refused(runtime_engine, "DELETE FROM ai_price_versions", "permission denied")
        await _refused(runtime_engine, "DELETE FROM ai_attempts", "permission denied")
        await _refused(runtime_engine, "DELETE FROM ai_reservations", "permission denied")
        await _refused(
            runtime_engine,
            "UPDATE ai_budget_counters SET limit_micro_inr = 999999999",
            "permission denied",
        )

        # The runtime's own accounting still succeeds on granted columns (no over-denial).
        async with runtime_engine.begin() as connection:
            await connection.execute(
                text("UPDATE ai_budget_counters SET updated_at = now() WHERE scope = 'tts'")
            )
    finally:
        await runtime_engine.dispose()
        await owner_engine.dispose()
