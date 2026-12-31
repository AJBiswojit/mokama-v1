"""Prompt 19 Batch 19C-1 section 7: cancellation, cleanup failure and recovery races.

Each case uses real PostgreSQL and Redis, and synchronises on events rather than sleeps. The
existing cases (cancellation during submission, crash after the durable attempt, crash after the
provider response, settlement failure, and the stale-sweep refusal) live in
``test_ai_stt_service.py`` and are cited in the status document, not duplicated here.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import httpx
import pytest
from app.core.uow import UnitOfWork
from app.modules.ai import budget
from sqlalchemy import text

from tests.integration.ai_consent_support import quota_redis  # noqa: F401
from tests.integration.test_ai_stt_service import (
    NOW,
    RESERVED_BOUND,
    Script,
    _account,
    _lease_held,
    _ok,
    _provider,
    _run,
    _seed_prices,
    _state,
)

pytestmark = pytest.mark.integration

# ruff: noqa: F811


async def _attempt_id(sessionmaker: Any) -> uuid.UUID:
    async with UnitOfWork(sessionmaker) as uow:
        value = await uow.session.scalar(text("SELECT id FROM ai_attempts ORDER BY created_at"))
    assert value is not None
    return uuid.UUID(str(value))


async def test_repeated_cancellation_during_cleanup_still_records_unknown(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    sent = asyncio.Event()

    async def hang(_r: httpx.Request) -> httpx.Response:
        sent.set()
        await asyncio.Event().wait()
        return _ok()

    task = asyncio.create_task(
        _run(sessionmaker, quota_redis, _provider(Script(hang)), account=account, key="rc-1")
    )
    await sent.wait()
    task.cancel()
    await asyncio.sleep(0)  # the first cancellation is delivered and cleanup begins
    task.cancel()  # a second cancellation arrives during cleanup
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await _state(sessionmaker)
    assert state["attempts"] == ["unknown"] and state["reservations"] == ["unknown"]
    assert state["unknown"] == RESERVED_BOUND and state["committed"] == 0
    assert not await _lease_held(quota_redis, account)


async def test_cancellation_after_provider_answer_before_settlement_keeps_exposure(
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    reached = asyncio.Event()
    never = asyncio.Event()

    async def blocked_settlement(*_a: object, **_k: object) -> None:
        reached.set()
        await never.wait()

    monkeypatch.setattr(budget, "record_success", blocked_settlement)
    task = asyncio.create_task(
        _run(
            sessionmaker,
            quota_redis,
            _provider(Script(lambda _r: _ok())),
            account=account,
            key="cs-1",
        )
    )
    await reached.wait()  # the provider has answered; settlement is in progress
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await _state(sessionmaker)
    assert state["attempts"] == ["unknown"]  # never settled as succeeded, never released
    assert state["reservations"] == ["unknown"]
    assert state["committed"] == 0 and state["unknown"] == RESERVED_BOUND


async def test_failed_unknown_persistence_leaves_recoverable_in_flight_evidence(
    sessionmaker: Any,
    truncate_tables: None,
    quota_redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic read timeout", request=request)

    async def broken_unknown(*_a: object, **_k: object) -> None:
        raise RuntimeError("synthetic database failure while recording UNKNOWN")

    monkeypatch.setattr(budget, "record_unknown", broken_unknown)
    outcome = await _run(
        sessionmaker, quota_redis, _provider(Script(timeout)), account=account, key="fu-1"
    )
    assert outcome.reason == "unknown_outcome"
    state = await _state(sessionmaker)
    # The write failed, so the attempt is still in flight and the money is still reserved.
    assert state["attempts"] == ["submitting"]
    assert state["reservations"] == ["submitting"] and state["reserved"] == RESERVED_BOUND
    assert state["committed"] == 0
    assert not await _lease_held(quota_redis, account)  # cleanup still released the lease

    # The recovery sweep finds it and records UNKNOWN without releasing the money.
    monkeypatch.undo()
    later = NOW + dt.timedelta(hours=1)
    attempt = await _attempt_id(sessionmaker)  # resolved before the transaction opens
    async with UnitOfWork(sessionmaker) as uow:
        await budget.expire_inflight_attempt(
            uow.session,
            attempt_id=attempt,
            now=later,
            ttl=dt.timedelta(minutes=10),
        )
    final = await _state(sessionmaker)
    assert final["attempts"] == ["unknown"] and final["reservations"] == ["unknown"]
    # UNKNOWN keeps its reserved capacity: the same amount is held and classified as unknown.
    assert final["unknown"] == RESERVED_BOUND and final["reserved"] == RESERVED_BOUND


async def test_late_completion_after_expiry_cannot_double_settle(
    sessionmaker: Any, truncate_tables: None, quota_redis: Any
) -> None:
    await _seed_prices(sessionmaker)
    account = await _account(sessionmaker)
    sent = asyncio.Event()
    release = asyncio.Event()

    async def late(_r: httpx.Request) -> httpx.Response:
        sent.set()
        await release.wait()
        return _ok()

    task = asyncio.create_task(
        _run(sessionmaker, quota_redis, _provider(Script(late)), account=account, key="late-1")
    )
    await sent.wait()
    # Recovery races the live request: the attempt is expired to UNKNOWN first.
    attempt = await _attempt_id(sessionmaker)  # resolved before the transaction opens
    async with UnitOfWork(sessionmaker) as uow:
        await budget.expire_inflight_attempt(
            uow.session,
            attempt_id=attempt,
            now=NOW + dt.timedelta(hours=1),
            ttl=dt.timedelta(minutes=10),
        )
    release.set()  # the late answer now arrives
    outcome = await task
    assert outcome.status == "manual_fallback"  # the late result is not settled as success
    state = await _state(sessionmaker)
    assert state["attempts"] == ["unknown"] and state["reservations"] == ["unknown"]
    assert state["committed"] == 0  # no double settlement
    assert state["unknown"] == RESERVED_BOUND
