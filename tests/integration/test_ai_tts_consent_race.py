"""Prompt 19, Batch 19C-2 closure: consent race refund and generation-anchored retention.

Real PostgreSQL, Redis and private local storage. The race is made deterministic: the TTS service
is wrapped so that a consent withdrawal commits after the read-only pre-check and after the quota
charge, immediately before the cache-delivery re-check. Assertions read persisted state: the
rolling TTS counter members in Redis, reservations, attempts, index rows and provider calls.
"""

# ruff: noqa: F811  (pytest fixture parameters shadow the imported fixture by design)
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import datetime as dt
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.errors import AppError
from app.core.uow import _TRANSACTION_DEPTH, UnitOfWork
from app.modules.ai import consent, quota, tts, tts_cache
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.integration.ai_consent_support import grant_ai, quota_redis  # noqa: F401
from tests.integration.test_ai_tts_service import (
    ENABLED,
    NOW,
    SECRET,
    FakeTts,
    _notification,
    _rows,
    _speak,
    env,  # noqa: F401  (pytest fixture)
)

pytestmark = pytest.mark.integration

RACE_AT = NOW + dt.timedelta(minutes=5)


async def _tts_members(redis: Any, account: Any) -> set[str]:
    """Charge tokens in this account's rolling TTS quota window only (other accounts excluded)."""
    members: set[str] = set()
    pattern = f"ai:rquota:tts:{quota._account_digest(account)}*"
    async for key in redis.scan_iter(match=pattern):
        if await redis.type(key) == "zset":
            members |= set(await redis.zrange(key, 0, -1))
    return members


async def _reservation_states(sessionmaker: Any) -> list[str]:
    async with UnitOfWork(sessionmaker) as uow:
        result = await uow.session.execute(text("SELECT state FROM ai_reservations"))
        return sorted(str(r[0]) for r in result)


async def _withdraw(sessionmaker: Any, account: Any, purpose: str, when: dt.datetime) -> None:
    await consent.withdraw(
        sessionmaker,
        FrozenClock(when),
        account=account,
        purpose=purpose,
        ip_hash="0" * 64,
        agent="synthetic-test-agent",
    )


async def _in_concurrent_task(coro: Any) -> None:
    """Run ``coro`` as a separate task with its own transaction depth, as another request would.

    The unit of work refuses a transaction opened inside another open transaction in the same
    task. A concurrent request is a different task, so it gets a fresh depth here.
    """
    context = contextvars.copy_context()
    context.run(_TRANSACTION_DEPTH.set, 0)
    await asyncio.create_task(coro, context=context)


def _race_before_delivery(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, Any],
    *,
    purpose: str,
    concurrent_charge: bool = False,
    holder: dict[str, Any] | None = None,
) -> None:
    """Commit a withdrawal in the exact window between the cache read and the delivery re-check.

    The first ``find_active`` read sees the audio as active. Then, in a separate committed
    transaction, consent is withdrawn (and optionally a legitimate concurrent request is charged).
    The service's own ``_require_both`` in the same transaction then refuses. This is the window
    the closure describes; the withdrawal hook cannot invalidate a row this transaction has not
    yet written, so the read still returns it.
    """
    real_find_active = tts_cache.find_active
    raced = {"done": False}
    sink: dict[str, Any] = holder if holder is not None else {}

    async def racing_find_active(session: Any, **kwargs: Any) -> Any:
        row = await real_find_active(session, **kwargs)
        if not raced["done"]:
            raced["done"] = True
            if concurrent_charge:
                # A legitimate concurrent request by the same account, charged before the race.
                sink["legit"] = await quota.charge(
                    env["redis"],
                    policy=quota.TTS_HOURLY,
                    account=env["owner"],
                    op=quota.operation_digest("synthetic-concurrent-legit"),
                    now=RACE_AT,
                )
            # A concurrent request's own task: its own transaction, not nested in this one.
            await _in_concurrent_task(
                _withdraw(env["sessionmaker"], env["owner"], purpose, RACE_AT)
            )
        return row

    monkeypatch.setattr(tts_cache, "find_active", racing_find_active)


async def _generate_one(env: dict[str, Any]) -> Any:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    outcome = await _speak(env, notification=note, key="synthetic-tts-first")
    assert outcome.status == "audio" and outcome.cache == "generated"
    return note


# ---- Consent withdrawal between the pre-check and cache delivery ----------------------------


@pytest.mark.parametrize(
    "purpose",
    [consent.PURPOSE_AI_PROCESSING, consent.PURPOSE_VOICE_PROCESSING],
    ids=["AI_PROCESSING", "VOICE_PROCESSING"],
)
async def test_withdrawal_before_delivery_refuses_and_releases_only_its_own_charge(
    env: Any, monkeypatch: pytest.MonkeyPatch, purpose: str
) -> None:
    note = await _generate_one(env)
    members_before = await _tts_members(env["redis"], env["owner"])
    assert len(members_before) == 1  # the first generation's own charge remains
    counters_before = await _counters_snapshot(env)
    provider = env["provider"]
    calls_before = len(provider.calls)

    _race_before_delivery(monkeypatch, env, purpose=purpose)
    with pytest.raises(AppError) as info:
        await _speak(env, notification=note, key="synthetic-tts-race", now=RACE_AT)

    assert info.value.code in {"AI_CONSENT_REQUIRED", "AI_CONSENT_VERSION_OUTDATED"}
    # No audio, no provider request, no new reservation, accounting history unchanged.
    assert len(provider.calls) == calls_before
    assert await _counters_snapshot(env) == counters_before
    # The refused request's quota charge is released, so only the first generation remains.
    assert await _tts_members(env["redis"], env["owner"]) == members_before


async def test_concurrent_legitimate_charge_survives_the_refused_request_refund(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = await _generate_one(env)
    first = await _tts_members(env["redis"], env["owner"])
    holder: dict[str, Any] = {}
    _race_before_delivery(
        monkeypatch,
        env,
        purpose=consent.PURPOSE_VOICE_PROCESSING,
        concurrent_charge=True,
        holder=holder,
    )
    with pytest.raises(AppError):
        await _speak(env, notification=note, key="synthetic-tts-race-2", now=RACE_AT)

    legit = holder["legit"]
    assert legit.outcome == "charged"
    # Only the refused request's token is removed; the legitimate concurrent charge is kept.
    assert await _tts_members(env["redis"], env["owner"]) == first | {legit.token}


async def test_repeated_cleanup_of_one_charge_removes_it_once(env: Any) -> None:
    charge = await quota.charge(
        env["redis"],
        policy=quota.TTS_HOURLY,
        account=env["owner"],
        op=quota.operation_digest("synthetic-repeat-cleanup"),
        now=NOW,
    )
    assert charge.token in await _tts_members(env["redis"], env["owner"])
    await quota.refund(env["redis"], charge)
    await quota.refund(env["redis"], charge)
    await quota.refund(env["redis"], charge)
    assert charge.token not in await _tts_members(env["redis"], env["owner"])


async def test_redis_failure_during_compensation_keeps_the_refusal_and_over_counts(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = await _generate_one(env)
    members_before = await _tts_members(env["redis"], env["owner"])

    class RefundOutage:
        """Delegates everything to the real client, except the rolling refund script."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def register_script(self, script: str) -> Any:
            if script == quota._ROLLING_REFUND_SCRIPT:

                async def unavailable(**_: Any) -> None:
                    raise RedisConnectionError("synthetic refund outage")

                return unavailable
            return self._inner.register_script(script)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    env["redis"] = RefundOutage(env["redis"])
    _race_before_delivery(monkeypatch, env, purpose=consent.PURPOSE_AI_PROCESSING)
    with pytest.raises(AppError) as info:
        await _speak(env, notification=note, key="synthetic-tts-race-3", now=RACE_AT)

    # The original refusal reaches the caller, not the Redis error.
    assert info.value.code in {"AI_CONSENT_REQUIRED", "AI_CONSENT_VERSION_OUTDATED"}
    # The unreleased charge over-counts (fail closed); it is never silently dropped or doubled.
    assert len(await _tts_members(env["redis"], env["owner"])) == len(members_before) + 1


async def _counters_snapshot(env: dict[str, Any]) -> dict[str, Any]:
    async with UnitOfWork(env["sessionmaker"]) as uow:
        budget = (
            await uow.session.execute(
                text(
                    "SELECT COALESCE(SUM(committed_micro_inr),0), "
                    "COALESCE(SUM(reserved_micro_inr),0),"
                    " COALESCE(SUM(unknown_micro_inr),0) "
                    "FROM ai_budget_counters WHERE scope = 'tts'"
                )
            )
        ).one()
        attempts = (
            await uow.session.execute(text("SELECT count(*) FROM ai_attempts"))
        ).scalar_one()
    return {
        "budget": tuple(int(v) for v in budget),
        "reservations": await _reservation_states(env["sessionmaker"]),
        "attempts": int(attempts),
    }


# ---- Generation-anchored retention (D-19-M clarification B) --------------------------------


async def test_retention_clock_starts_at_generation_not_at_admission(
    env: Any, sessionmaker: Any
) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    admitted = NOW
    generated = NOW + dt.timedelta(minutes=12)
    provider = FakeTts()
    env["provider"] = provider
    outcome = await tts.synthesize_notification(
        env["sessionmaker"],
        gate=ENABLED,
        provider=provider,
        storage=env["storage"],
        account=env["owner"],
        notification_id=note,
        key="synthetic-tts-anchor",
        now=admitted,
        cache_secret=SECRET,
        production=False,
        quota_client=env["redis"],
        clock=lambda: generated,
    )
    assert outcome.status == "audio"
    row = (await _rows(env["sessionmaker"]))[0]
    assert row["status"] == "active"
    assert row["created_at"] == admitted
    # The 30-day period starts at successful generation, never at admission.
    assert row["expires_at"] == generated + dt.timedelta(days=30)
    assert row["expires_at"] != admitted + dt.timedelta(days=30)
    async with UnitOfWork(env["sessionmaker"]) as uow:
        generated_at = (
            await uow.session.execute(
                text("SELECT generated_at FROM ai_tts_audio WHERE id = :i"), {"i": row["id"]}
            )
        ).scalar_one()
    assert generated_at == generated


async def test_pending_entry_carries_no_retention_instant_before_generation(
    env: Any, sessionmaker: Any
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        result = await uow.session.execute(
            text(
                "SELECT generated_at, expires_at FROM ai_tts_audio WHERE status = 'pending' LIMIT 1"
            )
        )
        assert result.first() is None  # no pending row exists outside a generation
    # The schema refuses a pending row that carries a retention instant.
    with pytest.raises(DBAPIError, match="ai_tts_retention_anchor"):
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text(
                    "INSERT INTO ai_tts_audio (id, account_id, source_kind, source_id, "
                    "cache_digest,"
                    " storage_key, status, locale, provider_language, speaker, model,"
                    " sample_rate_hz, template_version, characters, created_at, expires_at,"
                    " deletion_state, deletion_attempts, updated_at, generated_at)"
                    " VALUES (gen_random_uuid(), :acc, 'notification', gen_random_uuid(),"
                    " repeat('a', 64), 'final/' || repeat('b', 64), 'pending', 'en', 'en-IN',"
                    " 'shubh', 'bulbul:v3', 22050, 1, 10, :now, :now, 'pending', 0, :now, :now)"
                ),
                {"acc": env["owner"], "now": NOW},
            )


# ---- Consent lifecycle: withdraw, re-grant, no revival, and cleanup never touches replacements --


@pytest.mark.parametrize(
    "purpose",
    [consent.PURPOSE_AI_PROCESSING, consent.PURPOSE_VOICE_PROCESSING],
    ids=["AI_PROCESSING", "VOICE_PROCESSING"],
)
async def test_withdraw_regrant_then_new_identity_and_no_revival_of_the_old_audio(
    env: Any, sessionmaker: Any, purpose: str
) -> None:
    note = await _notification(env["sessionmaker"], user=env["owner"])
    provider = FakeTts()
    env["provider"] = provider
    first = await _speak(env, notification=note, key="synthetic-life-1")
    assert first.cache == "generated"
    old_row = (await _rows(sessionmaker))[0]
    old_key = old_row["storage_key"]

    # Withdrawal: immediate invalidation with physical deletion still pending.
    await _withdraw(sessionmaker, env["owner"], purpose, RACE_AT)
    invalidated = (await _rows(sessionmaker))[0]
    assert invalidated["status"] == "invalidated"
    assert invalidated["invalidation_reason"] == "consent_withdrawn"
    assert invalidated["deletion_state"] == "pending"

    # Immediate denial while withdrawn: no delivery and no provider submission.
    calls = len(provider.calls)
    with pytest.raises(AppError) as denied:
        await _speak(env, notification=note, key="synthetic-life-2", now=RACE_AT)
    assert denied.value.code == "AI_CONSENT_REQUIRED"
    assert len(provider.calls) == calls

    # Re-grant before physical deletion: the old identity must still not come back.
    await grant_ai(sessionmaker, account=env["owner"], purpose=purpose, now=RACE_AT)
    second = await _speak(
        env, notification=note, key="synthetic-life-3", now=RACE_AT + dt.timedelta(minutes=1)
    )
    assert second.status == "audio" and second.cache == "generated"
    assert len(provider.calls) == calls + 1

    rows = await _rows(sessionmaker)
    assert len(rows) == 2
    old, new = rows[0], rows[1]
    assert old["id"] == old_row["id"] and old["status"] == "invalidated"
    assert old["invalidation_reason"] == "consent_withdrawn"
    assert new["status"] == "active" and new["id"] != old["id"]
    assert new["storage_key"] != old_key  # a new random object, a new identity

    # The invalidated row can never become servable again.
    async with UnitOfWork(sessionmaker) as uow:
        revived = await tts_cache.activate(uow.session, row_id=old["id"], byte_size=10, now=RACE_AT)
    assert revived is False

    # Cleanup of the old audio removes only the old object, never the replacement.
    swept = await tts_cache.sweep_once(
        sessionmaker, env["storage"], now=RACE_AT + dt.timedelta(minutes=2)
    )
    assert swept["deleted"] == 1
    with pytest.raises(FileNotFoundError):
        await env["storage"].read(old_key, limit=10)
    replacement = await env["storage"].read(new["storage_key"], limit=10_000_000)
    assert replacement

    # The replacement serves as a private hit, with no further provider submission.
    third = await _speak(
        env, notification=note, key="synthetic-life-4", now=RACE_AT + dt.timedelta(minutes=3)
    )
    assert third.cache == "hit"
    assert len(provider.calls) == calls + 1


async def test_outdated_consent_notice_version_cannot_serve_cached_audio(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = await _generate_one(env)
    provider = env["provider"]
    calls = len(provider.calls)
    members = await _tts_members(env["redis"], env["owner"])

    original = consent.notice_for

    def superseded(purpose: str, language: str, *, production: bool) -> Any:
        notice = original(purpose, language, production=production)
        if notice is None:
            return None
        return dataclasses.replace(notice, version=f"{notice.version}-superseded")

    monkeypatch.setattr(consent, "notice_for", superseded)
    with pytest.raises(AppError) as info:
        await _speak(env, notification=note, key="synthetic-tts-outdated", now=RACE_AT)
    assert info.value.code == "AI_CONSENT_VERSION_OUTDATED"
    # Refused before any quota charge, delivery or provider submission.
    assert len(provider.calls) == calls
    assert await _tts_members(env["redis"], env["owner"]) == members
