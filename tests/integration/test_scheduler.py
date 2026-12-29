"""Prompt 09 scheduler integration tests (§28 mandatory matrix + evidence sets).

Runs against real PostgreSQL (schema migrated to the Prompt 09 head) and, for
the heartbeat contract, real Redis. Time is driven by ``FrozenClock`` so retry
timing is exact and jitter-free. Test registries are private to this module:
no synthetic handler ever enters the production registry.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import ApprovalRequest, OTPEvent, User
from app.db.models.trust_ops import AuditLog, Notification, NotificationDelivery, ScheduledAction
from app.modules.scheduler import repository, service
from app.modules.scheduler.contracts import (
    ActionConflictError,
    CancelResult,
    Claim,
    FailureClass,
    Handler,
    HandlerContext,
    HandlerMode,
    HandlerRegistry,
    HandlerResult,
    RetryableInfraError,
    SelfManagedContext,
    StaleClaimError,
)
from app.modules.scheduler.handlers import production_registry
from app.modules.scheduler.service import InvalidActionStateError, UnsupportedActionError
from app.workers.scheduler_loop import PLANNED_HEARTBEAT_KEY, SchedulerEngine
from sqlalchemy import select, text

pytestmark = pytest.mark.integration

DUE = dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.UTC)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class _FakeRedis:
    """Minimal async key-value stand-in for engine heartbeat writes."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, *, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.store.pop(key, None)


def _engine(
    sessions: Any,
    settings: Any,
    clock: Any,
    registry: HandlerRegistry,
    redis: Any = None,
) -> SchedulerEngine:
    return SchedulerEngine(
        sessions,
        settings,
        clock,
        redis or _FakeRedis(),  # type: ignore[arg-type]
        registry,
    )


async def _insert_user(sessions: Any, user_id: uuid.UUID) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(User(id=user_id, phone_e164=f"+916{user_id.int % 10**9:09d}"))


async def _fetch(session: Any, action_id: uuid.UUID) -> ScheduledAction | None:
    row: ScheduledAction | None = (
        await session.raw.execute(select(ScheduledAction).where(ScheduledAction.id == action_id))
    ).scalar_one_or_none()
    return row


async def _audit_rows(session: Any, *, action: str, entity_type: str) -> list[Any]:
    return list(
        (
            await session.raw.execute(
                select(AuditLog).where(
                    AuditLog.action == action, AuditLog.entity_type == entity_type
                )
            )
        )
        .scalars()
        .all()
    )


def _claim_of(row: ScheduledAction) -> Claim:
    return Claim(
        action_id=row.id,
        action_type=row.action_type,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        logical_key=row.logical_key,
        payload=dict(row.payload or {}),
        lease_token=row.lease_token,
        fencing_token=row.fencing_token,
        attempts=row.attempts,
        original_run_at=row.original_run_at,
    )


# --------------------------------------------------------------------------
# A. Durable logical identity across ALL lifecycle states
# --------------------------------------------------------------------------


async def test_schedule_identity_is_exact_and_replay_never_resets(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        result = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    assert result.created is True
    assert result.action.logical_key == f"APPROVAL_QUEUE_SLA_20H:approval_request:{entity}:v1"
    assert result.action.generation == 1
    first_id = result.action.id

    # Replay after completion must not recreate or reset.
    async with UnitOfWork(sessionmaker) as uow:
        done = await repository.lock_action(uow.session, first_id)
        assert done is not None
        await service.complete_locked(
            done, result=HandlerResult(result={"ok": True}), now=frozen_clock.now()
        )
    async with UnitOfWork(sessionmaker) as uow:
        replay = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE + dt.timedelta(hours=5),
            payload={"submitted_at": DUE.isoformat()},
        )
    assert replay.created is False
    assert replay.action.id == first_id
    assert replay.action.status == "done"  # never reset to pending
    assert replay.action.run_at == DUE  # due provenance preserved

    # Replay after cancellation must not recreate either.
    other = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_24H",
            entity_type="approval_request",
            entity_id=other,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    async with UnitOfWork(sessionmaker) as uow:
        cancelled = await service.cancel(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_24H",
            entity_id=other,
            reason="review_decided",
            now=frozen_clock.now(),
        )
    assert cancelled == "cancelled"
    async with UnitOfWork(sessionmaker) as uow:
        replay2 = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_24H",
            entity_type="approval_request",
            entity_id=other,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    assert replay2.created is False
    assert replay2.action.status == "cancelled"


async def test_conflicting_payload_is_rejected(sessionmaker: Any, truncate_tables: None) -> None:
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(ActionConflictError):
            await service.schedule(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_20H",
                entity_type="approval_request",
                entity_id=entity,
                run_at=DUE,
                payload={"submitted_at": (DUE + dt.timedelta(hours=1)).isoformat()},
            )


async def test_supersession_creates_next_generation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        first = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    async with UnitOfWork(sessionmaker) as uow:
        second = await service.supersede(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_id=entity,
            run_at=DUE + dt.timedelta(hours=1),
            payload={"submitted_at": (DUE + dt.timedelta(minutes=30)).isoformat()},
            reason="submission_deadline_changed",
            now=frozen_clock.now(),
        )
    assert second.created is True
    assert second.action.generation == 2
    assert second.action.logical_key == f"APPROVAL_QUEUE_SLA_20H:approval_request:{entity}:v2"
    async with UnitOfWork(sessionmaker) as uow:
        old_row = await _fetch(uow.session, first.action.id)
        new_row = await _fetch(uow.session, second.action.id)
    assert old_row is not None and new_row is not None
    assert old_row.superseded_by == new_row.id
    assert old_row.status == "cancelled"  # superseded rows leave the active set
    assert new_row.original_run_at == DUE + dt.timedelta(hours=1)


# --------------------------------------------------------------------------
# B. Claim and fencing
# --------------------------------------------------------------------------


async def test_claims_are_committed_before_execution_and_bounded(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    for i in range(3):
        async with UnitOfWork(sessionmaker) as uow:
            await repository.insert_action(
                uow.session,
                logical_key=f"TEST_CLAIM:demo:{i}:v1",
                action_type="TEST_CLAIM",
                entity_type="demo",
                entity_id=uuid.uuid4(),
                generation=1,
                run_at=DUE + dt.timedelta(seconds=i),
                payload={},
            )
    now = DUE + dt.timedelta(seconds=5)  # all three rows are due
    async with UnitOfWork(sessionmaker) as uow:
        claimed = await repository.claim_due(
            uow.session, now=now, limit=2, max_attempts=6, lease_seconds=120
        )
    assert len(claimed) == 2  # bounded batch
    assert claimed[0].run_at <= claimed[1].run_at  # FIFO by run_at
    for row in claimed:
        assert row.status == "running"
        assert row.attempts == 1  # reserved at claim time
        assert row.lease_token is not None
        assert row.lease_expires_at == now + dt.timedelta(seconds=120)
        assert row.fencing_token >= 1
    # Claims are committed: a second instance cannot see them.
    async with UnitOfWork(sessionmaker) as uow:
        again = await repository.claim_due(
            uow.session, now=now, limit=2, max_attempts=6, lease_seconds=120
        )
    assert [row.logical_key for row in again] == ["TEST_CLAIM:demo:2:v1"]


async def test_expired_lease_reclaim_burns_attempt(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_CRASH:demo:1:v1",
            action_type="TEST_CRASH",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    action_id = inserted.id
    async with UnitOfWork(sessionmaker) as uow:
        claimed = await repository.claim_due(
            uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
        )
    assert len(claimed) == 1 and claimed[0].attempts == 1

    # Crash: nothing completes. The claim is durable, so the attempt is burned.
    frozen_clock.advance(seconds=121)
    async with UnitOfWork(sessionmaker) as uow:
        requeued, exhausted = await service.recover_expired(
            uow.session, now=frozen_clock.now(), max_attempts=6, limit=50
        )
    assert requeued == 1 and exhausted == []
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, action_id)
    assert row is not None
    assert row.status == "pending"
    assert row.attempts == 1  # the crash burned exactly one attempt
    assert row.lease_token is None


async def test_exhausted_abandoned_claim_fails(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_CRASH:demo:6:v1",
            action_type="TEST_CRASH",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    action_id = inserted.id
    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())

    # Six consecutive abandoned claims (durable attempts burned by "crashes"),
    # each recovered by the engine's recovery step.
    for _ in range(6):
        async with UnitOfWork(sessionmaker) as uow:
            row = await _fetch(uow.session, action_id)
            assert row is not None
            if row.run_at > frozen_clock.now():
                frozen_clock.set(row.run_at)  # wait for the backoff to elapse
        async with UnitOfWork(sessionmaker) as uow:
            rows = await repository.claim_due(
                uow.session, now=frozen_clock.now(), limit=5, max_attempts=6, lease_seconds=120
            )
        assert rows  # claim committed, then the "process dies" (no execution)
        frozen_clock.advance(seconds=121)  # lease expires
        await engine.tick()  # recovery: requeue within budget, alert when out

    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, action_id)
        audits = await _audit_rows(
            uow.session, action="scheduler.action_failed", entity_type="scheduled_action"
        )
    assert row is not None
    assert row.status == "failed"
    assert row.error_class == FailureClass.EXHAUSTED.value
    assert row.completed_at is not None
    # Exhausted abandoned claims are audited and alerting.
    assert len(audits) == 1
    assert audits[0].entity_id == action_id
    assert (audits[0].after or {}).get("catalogue_type") == "scheduler_action_failed"


async def test_stale_fencing_rejects_completion(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_FENCE:demo:1:v1",
            action_type="TEST_FENCE",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    async with UnitOfWork(sessionmaker) as uow:
        (row,) = await repository.claim_due(
            uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
        )
    stale = _claim_of(row)

    # A second claim after lease expiry wins a new fencing token.
    frozen_clock.advance(seconds=121)
    async with UnitOfWork(sessionmaker) as uow:
        await service.recover_expired(uow.session, now=frozen_clock.now(), max_attempts=6, limit=50)
    frozen_clock.advance(seconds=30)  # requeued with the exact first backoff
    async with UnitOfWork(sessionmaker) as uow:
        await repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=5, max_attempts=6, lease_seconds=120
        )

    # The old claim can no longer complete the action...
    async with UnitOfWork(sessionmaker) as uow:
        accepted = await service.complete_claim(
            uow.session, stale, result=HandlerResult(result={}), now=frozen_clock.now()
        )
    assert accepted is False
    # ...and a Mode A fence for it raises StaleClaimError.
    async with UnitOfWork(sessionmaker) as uow:
        ctx = HandlerContext(session=uow.session, claim=stale, clock=frozen_clock)
        with pytest.raises(StaleClaimError):
            await ctx.fence()


async def test_cancel_outcomes_are_deterministic(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await service.cancel(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_id=entity,
            reason="review_decided",
            now=frozen_clock.now(),
        )
    assert outcome == "cancelled"
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await service.cancel(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_id=entity,
            reason="review_decided",
            now=frozen_clock.now(),
        )
    assert outcome == "already_cancelled"

    # Cancelling a completed action is refused, never retroactive.
    entity2 = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        made = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_24H",
            entity_type="approval_request",
            entity_id=entity2,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
        done = await repository.lock_action(uow.session, made.action.id)
        assert done is not None
        await service.complete_locked(
            done, result=HandlerResult(result=None), now=frozen_clock.now()
        )
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await service.cancel(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_24H",
            entity_id=entity2,
            reason="review_decided",
            now=frozen_clock.now(),
        )
    assert outcome == "refused_completed"  # never a retroactive cancel


# --------------------------------------------------------------------------
# D. Transactional atomicity (Mode A: single owning transaction)
# --------------------------------------------------------------------------


async def test_mode_a_handler_failure_rolls_back_business_effect(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    registry = HandlerRegistry("test-atomicity")
    calls: list[str] = []

    async def run(ctx: HandlerContext) -> HandlerResult:
        calls.append(ctx.claim.logical_key)
        await ctx.fence()
        ctx.session.raw.add(
            AuditLog(
                actor_type="system",
                action="test.business_effect",
                entity_type="demo",
                entity_id=uuid.uuid4(),
                reason="must roll back with the handler",
            )
        )
        raise RetryableInfraError("simulated infrastructure failure")

    registry.register(Handler(action_type="TEST_ATOMIC", mode=HandlerMode.TRANSACTIONAL, run=run))
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_action(
            uow.session,
            logical_key="TEST_ATOMIC:demo:1:v1",
            action_type="TEST_ATOMIC",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)
    stats = await engine.tick()
    assert stats["executed"] == 1
    assert calls == ["TEST_ATOMIC:demo:1:v1"]

    async with UnitOfWork(sessionmaker) as uow:
        # The business effect rolled back with the owning transaction...
        assert (
            await _audit_rows(uow.session, action="test.business_effect", entity_type="demo") == []
        )
        # ...and the attempt was recorded with the exact first retry delay.
        row = (
            await uow.session.raw.execute(
                select(ScheduledAction).where(
                    ScheduledAction.logical_key == "TEST_ATOMIC:demo:1:v1"
                )
            )
        ).scalar_one()
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.run_at == frozen_clock.now() + dt.timedelta(seconds=30)


async def test_mode_a_success_commits_atomically(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    registry = HandlerRegistry("test-success")

    async def run(ctx: HandlerContext) -> HandlerResult:
        await ctx.fence()
        ctx.session.raw.add(
            AuditLog(
                actor_type="system",
                action="test.business_effect",
                entity_type="demo",
                entity_id=uuid.uuid4(),
                reason="commits with completion",
            )
        )
        return ctx.done(applied=True)

    registry.register(Handler(action_type="TEST_SUCCESS", mode=HandlerMode.TRANSACTIONAL, run=run))
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_SUCCESS:demo:1:v1",
            action_type="TEST_SUCCESS",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        effects = await _audit_rows(uow.session, action="test.business_effect", entity_type="demo")
        row = await _fetch(uow.session, inserted.id)
    assert len(effects) == 1  # handler effect + completion committed together
    assert row is not None
    assert row.status == "done"
    assert row.completed_at is not None
    assert row.result == {"applied": True}


# --------------------------------------------------------------------------
# E. Retry scheduling: exact backoff, no jitter, terminal alert
# --------------------------------------------------------------------------


async def test_retry_schedule_is_exact_and_terminates_with_alert(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    registry = HandlerRegistry("test-retry")
    attempts_seen: list[int] = []

    async def run(ctx: HandlerContext) -> HandlerResult:
        await ctx.fence()
        attempts_seen.append(ctx.claim.attempts)
        raise RetryableInfraError("always failing")

    registry.register(Handler(action_type="TEST_RETRY", mode=HandlerMode.TRANSACTIONAL, run=run))
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_RETRY:demo:1:v1",
            action_type="TEST_RETRY",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)

    for expected_delay in (30, 120, 600, 3600, 3600):  # exact, no jitter
        await engine.tick()
        async with UnitOfWork(sessionmaker) as uow:
            row = await _fetch(uow.session, inserted.id)
        assert row is not None and row.status == "pending"
        assert row.run_at == frozen_clock.now() + dt.timedelta(seconds=expected_delay)
        assert row.original_run_at == DUE  # original due provenance preserved
        frozen_clock.advance(seconds=expected_delay)

    # Sixth claim: terminal failure with error_class=exhausted and an audit.
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
        audits = await _audit_rows(
            uow.session, action="scheduler.action_failed", entity_type="scheduled_action"
        )
    assert row is not None
    assert row.status == "failed"
    assert row.error_class == FailureClass.EXHAUSTED.value
    assert row.completed_at is not None
    assert attempts_seen == [1, 2, 3, 4, 5, 6]
    assert len(audits) == 1
    assert audits[0].entity_id == inserted.id
    assert (audits[0].after or {}).get("catalogue_type") == "scheduler_action_failed"


async def test_invalid_payload_fails_immediately(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    # A manifest-governed type with a strict payload: empty payload is invalid
    # and fails immediately without dispatching any handler.
    async with UnitOfWork(sessionmaker) as uow:
        bad = await repository.insert_action(
            uow.session,
            logical_key="APPROVAL_QUEUE_SLA_20H:approval_request:x:v1",
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert bad is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, bad.id)
    assert row is not None
    assert row.status == "failed"
    assert row.error_class == FailureClass.INVALID_PAYLOAD.value
    assert row.attempts == 1  # one durable claim, no retry for invalid payloads


async def test_unsupported_actions_fail_observably(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    # Scheduling an unimplemented production action is refused up front.
    # Funding is implemented in Prompt 14, daily work in Prompt 15, disputes
    # in Prompt 17 and the honour-appeal overdue alert in Prompt 18; a
    # still-unimplemented type (MATCH_AUTOEXPIRE here) remains blocked.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(UnsupportedActionError):
            await service.schedule(
                uow.session,
                action_type="MATCH_AUTOEXPIRE",
                entity_type="work_unit",
                entity_id=uuid.uuid4(),
                run_at=DUE,
            )
    # A row that somehow exists for an unimplemented type fails observably.
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="MATCH_AUTOEXPIRE:appeal:x:v1",
            action_type="MATCH_AUTOEXPIRE",
            entity_type="work_unit",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    stats = await engine.tick()
    assert stats["executed"] >= 1
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
    assert row is not None
    assert row.status == "failed"
    assert row.error_class == FailureClass.UNSUPPORTED_HANDLER.value
    assert "unsupported" in (row.last_error or "")


# --------------------------------------------------------------------------
# F. Recurrence: local business date identity, latest-due catch-up only
# --------------------------------------------------------------------------


async def test_recurrence_covers_local_dates_and_catches_up_latest_only(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    registry = HandlerRegistry("test-recurrence")

    async def run(ctx: HandlerContext) -> HandlerResult:
        await ctx.fence()
        return ctx.done()

    for action_type in ("OTP_LOG_PURGE", "RETENTION_JOBS"):
        registry.register(Handler(action_type=action_type, mode=HandlerMode.TRANSACTIONAL, run=run))

    # FrozenClock starts 2026-01-01 00:00 UTC = 05:30 IST: the 02:00 IST
    # occurrence of 2026-01-01 is due.
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.action_type == "OTP_LOG_PURGE")
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].logical_key == "OTP_LOG_PURGE:daily:2026-01-01:v1"
    assert rows[0].entity_type == "recurring_occurrence"

    # A three-day gap produces only the most recent due occurrence: no backlog.
    frozen_clock.advance(days=3)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.action_type == "OTP_LOG_PURGE")
                )
            )
            .scalars()
            .all()
        )
    keys = sorted(row.logical_key for row in rows)
    assert keys == ["OTP_LOG_PURGE:daily:2026-01-01:v1", "OTP_LOG_PURGE:daily:2026-01-04:v1"]

    # Idempotent: running again materializes nothing new, in any state.
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        result = await uow.session.raw.execute(
            select(ScheduledAction).where(ScheduledAction.action_type == "OTP_LOG_PURGE")
        )
        assert len(list(result.scalars().all())) == 2


# --------------------------------------------------------------------------
# G. Handlers
# --------------------------------------------------------------------------


async def test_honour_verify_runs_existing_reconciliation(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    await engine.tick()  # materializes + executes today's 03:00 IST occurrence
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.action_type == "HONOUR_VERIFY")
                )
            )
            .scalars()
            .all()
        )
    assert rows and rows[0].logical_key == "HONOUR_VERIFY:daily:2026-01-01:v1"
    assert rows[0].status == "done"
    assert rows[0].result is not None  # the verification report is stored
    assert "run_verification" in (rows[0].result.get("state", {}).get("done_operations", {}))


async def test_ledger_verify_dedupes_findings_with_replay_state(
    sessionmaker: Any,
    test_settings: Any,
    truncate_tables: None,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay-stable state map: a crashed run resumes without re-alerting."""
    from app.modules.scheduler import handlers as handlers_module

    # Stable subjects: the content key must identify the same discrepancy
    # across runs, exactly like real findings about the same ledger rows.
    stable_findings = [
        handlers_module.Finding("unbalanced_group", "debit=100:credit=0", "subject-1"),
        handlers_module.Finding("stuck_tranche", "status=RELEASING", "subject-2"),
    ]

    async def fake_findings(sessions: Any, now: dt.datetime) -> list[Any]:
        return list(stable_findings)

    monkeypatch.setattr(handlers_module, "_ledger_findings", fake_findings)

    registry = production_registry()
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="LEDGER_VERIFY:daily:2026-01-01:v1",
            action_type="LEDGER_VERIFY",
            entity_type="recurring_occurrence",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None

    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)

    real_write = handlers_module.write_deduped_alerts
    write_calls = {"count": 0}

    async def crashing_write(sessions: Any, findings: list[Any], **kwargs: Any) -> dict[str, int]:
        write_calls["count"] += 1
        if write_calls["count"] == 2:
            raise RetryableInfraError("crash after first finding")
        return await real_write(sessions, findings, **kwargs)

    monkeypatch.setattr(handlers_module, "write_deduped_alerts", crashing_write)
    await engine.tick()  # writes finding 1, crashes on finding 2
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
    assert row is not None and row.status == "pending"  # retry scheduled after crash
    done_after_crash = (row.result or {}).get("state", {}).get("done_operations", {})
    assert sum(1 for key in done_after_crash if key.startswith("finding:")) == 1

    # Retry: the first finding is skipped via the replay state map, the second
    # is recorded, and nothing is duplicated.
    frozen_clock.advance(seconds=30)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
        findings_rows = await _audit_rows(
            uow.session, action="ledger.verify_mismatch", entity_type="ledger_verification"
        )
    assert row is not None and row.status == "done"
    assert len(findings_rows) == 2  # one alert per distinct finding, no duplicates
    assert row.result is not None
    done_ops = row.result.get("state", {}).get("done_operations", {})
    assert sum(1 for key in done_ops if key.startswith("finding:")) == 2


async def test_otp_log_purge_and_retention_jobs(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    now = frozen_clock.now()
    old_stamp = now - dt.timedelta(days=40)
    ancient_stamp = now - dt.timedelta(days=400)

    async with UnitOfWork(sessionmaker) as uow:
        old_otp = OTPEvent(
            phone_hash="h1", purpose="login", channel="sms", status="sent", created_at=old_stamp
        )
        fresh_otp = OTPEvent(
            phone_hash="h2", purpose="login", channel="sms", status="sent", created_at=now
        )
        uow.session.raw.add_all([old_otp, fresh_otp])
        await uow.session.flush()
        old_notification = Notification(
            user_id=user_id,
            notification_type="request_received",
            title_code="t",
            body_code="b",
            params={},
            language="en",
            template_version=1,
            rendered_title="t",
            rendered_body="b",
            stream_seq=1,
            dedupe_key="retention:old",
            created_at=ancient_stamp,
        )
        protected = Notification(
            user_id=user_id,
            notification_type="recovery_old_phone_notice",
            title_code="t",
            body_code="b",
            params={},
            language="en",
            template_version=1,
            rendered_title="t",
            rendered_body="b",
            stream_seq=2,
            dedupe_key="retention:protected",
            created_at=ancient_stamp,
        )
        uow.session.raw.add_all([old_notification, protected])
        await uow.session.flush()
        uow.session.raw.add_all(
            [
                NotificationDelivery(
                    notification_id=old_notification.id,
                    channel="in_app",
                    status="delivered",
                    operation_key="retention:old:in_app",
                    created_at=ancient_stamp,
                ),
                NotificationDelivery(
                    notification_id=protected.id,
                    channel="in_app",
                    status="delivered",
                    operation_key="retention:protected:in_app",
                    created_at=ancient_stamp,
                ),
            ]
        )

    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    await engine.tick()  # executes today's OTP_LOG_PURGE and RETENTION_JOBS
    async with UnitOfWork(sessionmaker) as uow:
        otp_rows = list((await uow.session.raw.execute(select(OTPEvent))).scalars().all())
        notifications = list((await uow.session.raw.execute(select(Notification))).scalars().all())
    # OTP purge: hashed-only rows older than 30 days are gone; fresh rows stay.
    assert [row.phone_hash for row in otp_rows] == ["h2"]
    # Retention: the 400-day-old evidence-free notification is purged with its
    # delivery; the protected mandatory-security/recovery type is preserved.
    assert [row.notification_type for row in notifications] == ["recovery_old_phone_notice"]


async def test_sla_reminders_with_live_revalidation(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    submitted_at = frozen_clock.now()
    async with UnitOfWork(sessionmaker) as uow:
        request = ApprovalRequest(
            user_id=user_id,
            role="worker",
            proposed_fields={},
            state="submitted",
            submitted_at=submitted_at,
            due_at=submitted_at + dt.timedelta(hours=24),
        )
        uow.session.raw.add(request)
        await uow.session.flush()
        for action_type, hours in service.APPROVAL_SLA_ACTIONS:
            await service.schedule(
                uow.session,
                action_type=action_type,
                entity_type="approval_request",
                entity_id=request.id,
                run_at=submitted_at + dt.timedelta(hours=hours),
                payload={"submitted_at": submitted_at.isoformat()},
            )
        request_id = request.id

    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    frozen_clock.advance(seconds=20 * 3600)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        reminders = await _audit_rows(
            uow.session,
            action="scheduler.approval_sla_reminder",
            entity_type="approval_request",
        )
    assert len(reminders) == 1  # 20h reminder fired; 24h overdue not yet
    assert reminders[0].entity_id == request_id
    assert (reminders[0].after or {}).get("catalogue_type") == "approval_overdue"

    frozen_clock.advance(seconds=4 * 3600)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        overdue = await _audit_rows(
            uow.session, action="scheduler.approval_sla_overdue", entity_type="approval_request"
        )
    assert len(overdue) == 1

    # A decided request must not alert: live revalidation makes it a noop.
    other_user = uuid.uuid4()
    await _insert_user(sessionmaker, other_user)
    other_submitted = frozen_clock.now()
    async with UnitOfWork(sessionmaker) as uow:
        request2 = ApprovalRequest(
            user_id=other_user,
            role="worker",
            proposed_fields={},
            state="approved",  # already decided before the timer fired
            submitted_at=other_submitted,
            due_at=other_submitted + dt.timedelta(hours=24),
        )
        uow.session.raw.add(request2)
        await uow.session.flush()
        for action_type, hours in service.APPROVAL_SLA_ACTIONS:
            await service.schedule(
                uow.session,
                action_type=action_type,
                entity_type="approval_request",
                entity_id=request2.id,
                run_at=other_submitted + dt.timedelta(hours=hours),
                payload={"submitted_at": other_submitted.isoformat()},
            )
    frozen_clock.advance(seconds=25 * 3600)
    await engine.tick()
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_type == "approval_request")
                )
            )
            .scalars()
            .all()
        )
        reminders2 = await _audit_rows(
            uow.session,
            action="scheduler.approval_sla_reminder",
            entity_type="approval_request",
        )
    decided = [row for row in rows if row.entity_id == request2.id]
    assert all(row.status == "done" for row in decided)  # noop outcomes complete
    assert all(row.result and "noop" in row.result for row in decided)
    assert len(reminders2) == 1  # no alert for the decided request


async def test_review_decision_cancels_pending_sla_timers(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """E11 step 6: the admin review decision cancels unneeded timers."""
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    submitted_at = frozen_clock.now()
    async with UnitOfWork(sessionmaker) as uow:
        request = ApprovalRequest(
            user_id=user_id,
            role="worker",
            proposed_fields={},
            state="submitted",
            submitted_at=submitted_at,
            due_at=submitted_at + dt.timedelta(hours=24),
        )
        uow.session.raw.add(request)
        await uow.session.flush()
        for action_type, hours in service.APPROVAL_SLA_ACTIONS:
            await service.schedule(
                uow.session,
                action_type=action_type,
                entity_type="approval_request",
                entity_id=request.id,
                run_at=submitted_at + dt.timedelta(hours=hours),
                payload={"submitted_at": submitted_at.isoformat()},
            )
        request_id = request.id

    # Same contract as admin_console.reviews.decide() applies on decision.
    async with UnitOfWork(sessionmaker) as uow:
        for action_type, _hours in service.APPROVAL_SLA_ACTIONS:
            outcome = await service.cancel(
                uow.session,
                action_type=action_type,
                entity_id=request_id,
                reason="review_decided",
                now=frozen_clock.now(),
            )
            assert outcome == "cancelled"
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_id == request_id)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 2
    assert all(row.status == "cancelled" for row in rows)
    assert all(row.cancelled_at is not None for row in rows)
    assert all(row.cancel_reason == "review_decided" for row in rows)


# --------------------------------------------------------------------------
# H. Mode B replay-stable state map (per business operation)
# --------------------------------------------------------------------------


async def test_mode_b_state_map_resumes_after_crash(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    registry = HandlerRegistry("test-mode-b")
    executed_ops: list[str] = []

    async def run(ctx: SelfManagedContext) -> HandlerResult:
        if not await ctx.renew():
            raise StaleClaimError("no longer current")
        for key in ("op-a", "op-b", "op-c"):
            if ctx.is_done(key):
                continue
            executed_ops.append(key)
            ctx.mark_done(key)
            if key == "op-b" and ctx.claim.attempts == 1:
                raise RetryableInfraError("crash after op-b")
        return HandlerResult(result={"ok": True})

    registry.register(Handler(action_type="TEST_MODE_B", mode=HandlerMode.SELF_MANAGED, run=run))
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_MODE_B:demo:1:v1",
            action_type="TEST_MODE_B",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)
    await engine.tick()  # runs op-a + op-b, crashes, persists state on retry
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
    assert row is not None and row.status == "pending"
    assert (row.result or {}).get("state", {}).get("done_operations", {}).keys() >= {
        "op-a",
        "op-b",
    }

    frozen_clock.advance(seconds=30)
    await engine.tick()  # resumes: only op-c runs
    assert executed_ops == ["op-a", "op-b", "op-c"]
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
    assert row is not None and row.status == "done"


# --------------------------------------------------------------------------
# I. Heartbeat
# --------------------------------------------------------------------------


async def test_heartbeat_written_after_tick_with_lag(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    redis = _FakeRedis()
    registry = HandlerRegistry("test-heartbeat")

    async def run(ctx: HandlerContext) -> HandlerResult:
        await ctx.fence()
        return ctx.done()

    registry.register(Handler(action_type="TEST_HB", mode=HandlerMode.TRANSACTIONAL, run=run))
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="TEST_HB:demo:1:v1",
            action_type="TEST_HB",
            entity_type="demo",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE - dt.timedelta(seconds=42),
            payload={},
        )
        assert inserted is not None
        inserted.attempts = 6  # claim budget spent: the row stays due-but-pending
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry, redis=redis)
    await engine.tick()
    raw = await redis.get(PLANNED_HEARTBEAT_KEY)
    assert raw is not None
    payload = json.loads(raw)
    assert payload["tick_at"] == frozen_clock.now().isoformat()
    assert payload["lag_seconds"] == 42  # lag = now - oldest due run_at
    assert payload["claimed"] == 0
    assert payload["status"] == "ok"
    assert payload["instance"] == engine.instance_id


# --------------------------------------------------------------------------
# J. Bounded idempotent reconciliation of pre-Prompt 09 submissions
# --------------------------------------------------------------------------


async def test_reconcile_preexisting_submissions(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    submitted_at = frozen_clock.now() - dt.timedelta(hours=30)  # legacy, overdue
    async with UnitOfWork(sessionmaker) as uow:
        request = ApprovalRequest(
            user_id=user_id,
            role="worker",
            proposed_fields={},
            state="submitted",
            submitted_at=submitted_at,
            due_at=submitted_at + dt.timedelta(hours=24),
        )
        uow.session.raw.add(request)
        await uow.session.flush()
        request_id = request.id

    async with UnitOfWork(sessionmaker) as uow:
        created = await service.reconcile_approval_sla(uow.session, now=frozen_clock.now())
    assert created == 2  # both SLA actions for the legacy submission

    # Idempotent: nothing new on repeat; completed/cancelled never recreated.
    async with UnitOfWork(sessionmaker) as uow:
        created = await service.reconcile_approval_sla(uow.session, now=frozen_clock.now())
    assert created == 0
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_id == request_id)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 2
    assert all(row.status == "pending" for row in rows)


# ==========================================================================
# Merge-gate evidence: fencing against BUSINESS mutations, concurrency,
# atomicity, hard-crash replay and heartbeat boundaries.
# ==========================================================================

_MARKER_REGISTRY = HandlerRegistry("test-stale-marker")


def _marker_registry() -> HandlerRegistry:
    """Synthetic DB-only handler: observable business effect = one audit row.

    The marker is written BEFORE the fence on purpose: fencing must roll back
    even a business mutation that a stale worker attempted first.
    """

    async def run(ctx: HandlerContext) -> HandlerResult:
        ctx.session.raw.add(
            AuditLog(
                actor_type="system",
                action="test.stale_marker",
                entity_type="demo",
                entity_id=ctx.claim.entity_id,
                after={"fencing_token": ctx.claim.fencing_token},
            )
        )
        await ctx.fence()
        return HandlerResult(result={"done": True})

    registry = HandlerRegistry("test-stale-marker")
    registry.register(
        Handler(action_type="TEST_STALE_MARKER", mode=HandlerMode.TRANSACTIONAL, run=run)
    )
    return registry


async def _run_marker_as_worker(
    sessionmaker: Any, registry: HandlerRegistry, claim: Claim, clock: Any
) -> dict[str, Any]:
    """Worker-side Mode A attempt: the engine's exact execution shape."""
    handler: Any = registry.get(claim.action_type)
    outcome: dict[str, Any] = {}
    async with UnitOfWork(sessionmaker) as uow:
        ctx = HandlerContext(session=uow.session, claim=claim, clock=clock)
        result = await handler.run(ctx)
        assert ctx.fenced_row is not None
        await service.complete_locked(ctx.fenced_row, result=result, now=clock.now())
        outcome = dict(result.result or {})
    return outcome


async def _marker_count(sessionmaker: Any, entity_id: uuid.UUID) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        rows = await _audit_rows(uow.session, action="test.stale_marker", entity_type="demo")
    return sum(1 for row in rows if row.entity_id == entity_id)


async def test_stale_worker_cannot_commit_business_mutation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The mandatory 7-step stale-worker scenario. A lease expiry hands the
    action to a second worker; the first worker's handler then runs and
    attempts its business write FIRST, but the stale claim is rejected and the
    write rolls back. Exactly one business mutation ever commits."""
    registry = _marker_registry()
    entity = uuid.uuid4()

    # 1. Worker A schedules (owns) the action.
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity,
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None

    # 2. Worker A claims it (fencing token 1).
    async with UnitOfWork(sessionmaker) as uow:
        (row_a,) = await repository.claim_due(
            uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
        )
    claim_a = _claim_of(row_a)
    assert claim_a.fencing_token == 1

    # 3. Worker A stalls; its lease expires.
    frozen_clock.advance(seconds=121)

    # 4. Worker B reclaims after lease recovery (fencing token 2).
    async with UnitOfWork(sessionmaker) as uow:
        requeued, exhausted = await service.recover_expired(
            uow.session, now=frozen_clock.now(), max_attempts=6, limit=50
        )
    assert (requeued, exhausted) == (1, [])
    frozen_clock.advance(seconds=30)  # exact first retry backoff
    async with UnitOfWork(sessionmaker) as uow:
        (row_b,) = await repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=5, max_attempts=6, lease_seconds=120
        )
    claim_b = _claim_of(row_b)
    assert claim_b.fencing_token == 2

    # 5. Worker A's handler attempt: business write first, fence second -> rejected.
    with pytest.raises(StaleClaimError):
        await _run_marker_as_worker(sessionmaker, registry, claim_a, frozen_clock)
    assert await _marker_count(sessionmaker, entity) == 0  # rolled back: not committed

    # 6. Worker B's handler runs and its completion commits.
    result = await _run_marker_as_worker(sessionmaker, registry, claim_b, frozen_clock)
    assert result == {"done": True}

    # 7. Exactly one business mutation is committed; the action is done.
    assert await _marker_count(sessionmaker, entity) == 1
    async with UnitOfWork(sessionmaker) as uow:
        final = await _fetch(uow.session, inserted.id)
    assert final is not None and final.status == "done"


async def test_concurrent_identical_schedule_creates_one_logical_action(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Two producers scheduling the identical action concurrently produce
    exactly one created row: one durable logical action."""
    entity = uuid.uuid4()

    async def produce() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await service.schedule(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_20H",
                entity_type="approval_request",
                entity_id=entity,
                run_at=DUE,
                payload={"submitted_at": DUE.isoformat()},
            )

    first, second = await asyncio.gather(produce(), produce())
    assert first.action.id == second.action.id
    assert [first.created, second.created].count(True) == 1
    async with UnitOfWork(sessionmaker) as uow:
        rows = (await uow.session.raw.execute(select(ScheduledAction))).scalars().all()
    assert len([row for row in rows if row.entity_id == entity]) == 1


async def test_outer_transaction_rollback_removes_action_intent(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Scheduling rides the caller's transaction: if the outer business
    transaction rolls back, the timer intent rolls back with it."""
    entity = uuid.uuid4()
    with pytest.raises(RuntimeError, match="outer business failure"):
        async with UnitOfWork(sessionmaker) as uow:
            await service.schedule(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_24H",
                entity_type="approval_request",
                entity_id=entity,
                run_at=DUE,
                payload={"submitted_at": DUE.isoformat()},
            )
            raise RuntimeError("outer business failure")
    async with UnitOfWork(sessionmaker) as uow:
        rows = (await uow.session.raw.execute(select(ScheduledAction))).scalars().all()
    assert [row for row in rows if row.entity_id == entity] == []


async def test_completion_persistence_failure_rolls_back_business_effect_and_audit(
    sessionmaker: Any,
    test_settings: Any,
    truncate_tables: None,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If persisting completion fails, the whole Mode A mutation transaction
    rolls back (business effect + audit), the claim is not silently dropped,
    and a later attempt commits the effects exactly once."""
    registry = _marker_registry()
    entity = uuid.uuid4()
    real_complete = service.complete_locked
    calls = {"n": 0}

    async def flaky_complete(*args: Any, **kwargs: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RetryableInfraError("simulated completion persistence failure")
        await real_complete(*args, **kwargs)

    monkeypatch.setattr(service, "complete_locked", flaky_complete)

    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity,
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry)

    await engine.tick()  # handler runs, completion persistence fails
    assert await _marker_count(sessionmaker, entity) == 0  # business effect rolled back
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
    assert row is not None
    assert row.status == "pending" and row.attempts == 1  # claim survived as a retry
    assert (row.last_error or "").startswith("retryable_infra")

    frozen_clock.advance(seconds=30)
    await engine.tick()
    assert await _marker_count(sessionmaker, entity) == 1  # exactly once
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted.id)
    assert row is not None and row.status == "done"


async def test_cancel_and_execution_concurrency_outcomes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Cancellations and executions race through the action-row lock: a cancel
    either wins before claim (nothing ever executes), wins against a running
    handler (whose fence then rejects the obsolete transition), or observes the
    completed state and cannot report the committed effect undone."""
    registry = _marker_registry()

    # (a) Cancel wins before any claim; a producer replay must not resurrect it.
    entity_a = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        scheduled_a = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity_a,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await service.cancel(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_id=entity_a,
            reason="user_cancelled",
            now=DUE,
        )
    assert outcome == CancelResult.CANCELLED
    async with UnitOfWork(sessionmaker) as uow:
        claimed = await repository.claim_due(
            uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
        )
        replay = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",  # same identity replay
            entity_type="approval_request",
            entity_id=entity_a,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    assert claimed == []
    assert replay.created is False  # never resurrected by a producer replay
    assert replay.action.id == scheduled_a.action.id
    assert replay.action.status == "cancelled"
    assert await _marker_count(sessionmaker, entity_a) == 0

    # (b) Cancellation wins against a running handler: fence rejects the write.
    entity_b = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        inserted_b = await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity_b}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity_b,
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted_b is not None
    async with UnitOfWork(sessionmaker) as uow:
        (row_b,) = await repository.claim_due(
            uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
        )
    claim_b = _claim_of(row_b)
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await service.cancel(
            uow.session,
            action_type="TEST_STALE_MARKER",
            entity_id=entity_b,
            reason="review_decided",
            now=DUE,
        )
    assert outcome == CancelResult.CANCELLED  # coordinated through the action-row lock
    with pytest.raises(StaleClaimError):
        await _run_marker_as_worker(sessionmaker, registry, claim_b, frozen_clock)
    assert await _marker_count(sessionmaker, entity_b) == 0  # cancelled action committed nothing

    # (c) Execution wins and commits: cancel observes done and cannot undo it.
    entity_c = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity_c}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity_c,
            generation=1,
            run_at=DUE,
            payload={},
        )
    async with UnitOfWork(sessionmaker) as uow:
        (row_c,) = await repository.claim_due(
            uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
        )
    claim_c = _claim_of(row_c)
    await _run_marker_as_worker(sessionmaker, registry, claim_c, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await service.cancel(
            uow.session,
            action_type="TEST_STALE_MARKER",
            entity_id=entity_c,
            reason="review_decided",
            now=DUE,
        )
    assert outcome == CancelResult.REFUSED_COMPLETED
    assert await _marker_count(sessionmaker, entity_c) == 1  # committed effect survives


async def test_supersession_chain_is_acyclic_and_never_self_links(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Successive supersessions form a finite, strictly-forward generation
    chain; terminal generations cannot be superseded."""
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        first = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    async with UnitOfWork(sessionmaker) as uow:
        second = await service.supersede(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_id=entity,
            run_at=DUE + dt.timedelta(hours=1),
            payload={"submitted_at": DUE.isoformat()},
            reason="work_start_edited",
            now=DUE,
        )
    async with UnitOfWork(sessionmaker) as uow:
        third = await service.supersede(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_id=entity,
            run_at=DUE + dt.timedelta(hours=2),
            payload={"submitted_at": DUE.isoformat()},
            reason="work_start_edited",
            now=DUE,
        )
    async with UnitOfWork(sessionmaker) as uow:
        rows = {
            row.id: row
            for row in (await uow.session.raw.execute(select(ScheduledAction))).scalars().all()
        }
    assert len(rows) == 3
    ids = [first.action.id, second.action.id, third.action.id]
    assert [rows[i].generation for i in ids] == [1, 2, 3]
    assert rows[first.action.id].superseded_by == second.action.id
    assert rows[second.action.id].superseded_by == third.action.id
    assert rows[third.action.id].superseded_by is None
    for row in rows.values():  # never self-linked
        assert row.superseded_by != row.id
    # Following the links always terminates (acyclic by construction).
    cursor: uuid.UUID | None = first.action.id
    seen: set[uuid.UUID] = set()
    while cursor is not None:
        assert cursor not in seen
        seen.add(cursor)
        cursor = rows[cursor].superseded_by

    # Completing the current generation makes further supersession impossible.
    async with UnitOfWork(sessionmaker) as uow:
        done = await repository.lock_action(uow.session, third.action.id)
        assert done is not None
        await service.complete_locked(done, result=HandlerResult(result=None), now=DUE)
    with pytest.raises(InvalidActionStateError):
        async with UnitOfWork(sessionmaker) as uow:
            await service.supersede(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_20H",
                entity_id=entity,
                run_at=DUE + dt.timedelta(hours=3),
                payload={"submitted_at": DUE.isoformat()},
                reason="too_late",
                now=DUE,
            )


async def test_mode_a_mutation_transaction_blocks_reclaim_until_commit(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """While a Mode A mutation transaction holds the action row lock, no
    concurrent claim or lease recovery can steal the action (SKIP LOCKED
    skips; the row stays protected for the whole mutation)."""
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity,
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None

    hold_entered = asyncio.Event()
    allow_release = asyncio.Event()

    async def worker_a() -> list[Any]:
        async with UnitOfWork(sessionmaker) as uow1:  # claim; txn stays open
            claimed = await repository.claim_due(
                uow1.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
            )
            hold_entered.set()
            await allow_release.wait()
        return claimed

    task_a = asyncio.create_task(worker_a())
    await hold_entered.wait()
    frozen_clock.advance(seconds=121)  # the lease now looks expired outside
    async with UnitOfWork(sessionmaker) as uow2:  # separate task: own transaction
        steal = await repository.claim_due(
            uow2.session, now=frozen_clock.now(), limit=5, max_attempts=6, lease_seconds=120
        )
        requeued, _ = await service.recover_expired(
            uow2.session, now=frozen_clock.now(), max_attempts=6, limit=50
        )
    assert steal == [] and requeued == 0  # locked: skipped, never stolen
    allow_release.set()
    assert len(await task_a) == 1

    # Once A's transaction commits, ordinary lease recovery applies.
    async with UnitOfWork(sessionmaker) as uow3:
        requeued, _ = await service.recover_expired(
            uow3.session, now=frozen_clock.now(), max_attempts=6, limit=50
        )
    assert requeued == 1


async def test_replay_after_failed_preserves_attempts_and_polling_never_resets(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A failed (terminal) action keeps its attempt count across later polls
    and producer replays: polling must not silently reset it."""
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        scheduled = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    inserted_id = scheduled.action.id
    async with UnitOfWork(sessionmaker) as uow:
        row = await repository.lock_action(uow.session, inserted_id)
        assert row is not None
        row.status = "failed"
        row.attempts = 3
        row.completed_at = frozen_clock.now()
        row.error_class = FailureClass.EXHAUSTED.value
    async with UnitOfWork(sessionmaker) as uow:
        replay = await service.schedule(
            uow.session,
            action_type="APPROVAL_QUEUE_SLA_20H",
            entity_type="approval_request",
            entity_id=entity,
            run_at=DUE,
            payload={"submitted_at": DUE.isoformat()},
        )
    assert replay.created is False
    assert replay.action.status == "failed" and replay.action.attempts == 3

    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    frozen_clock.advance(seconds=30)
    await engine.tick()  # polling sees a terminal row: nothing executes, nothing resets
    async with UnitOfWork(sessionmaker) as uow:
        row = await _fetch(uow.session, inserted_id)
    assert row is not None
    assert row.status == "failed" and row.attempts == 3


async def test_mode_b_hard_crash_loses_in_memory_progress_but_durable_dedupe_protects(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A HARD process crash loses the in-memory Mode B progress map (it exists
    only inside the handler until a graceful boundary persists it). Replay
    re-invokes the handler for ALL operations; the DURABLE authority against
    duplicated logical alerts is the content-keyed audit row, exactly as the
    HONOUR_VERIFY replay tests prove. Handler invocation is at-least-once."""
    from app.modules.scheduler import handlers as handlers_module

    stable_findings = [
        handlers_module.Finding("unbalanced_group", "debit=100:credit=0", "subject-h1"),
        handlers_module.Finding("stuck_tranche", "status=RELEASING", "subject-h2"),
    ]

    async def fake_findings(sessions: Any, now: dt.datetime) -> list[Any]:
        return list(stable_findings)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(handlers_module, "_ledger_findings", fake_findings)
        async with UnitOfWork(sessionmaker) as uow:
            inserted = await repository.insert_action(
                uow.session,
                logical_key="LEDGER_VERIFY:daily:2026-01-01:v1",
                action_type="LEDGER_VERIFY",
                entity_type="recurring_occurrence",
                entity_id=uuid.uuid4(),
                generation=1,
                run_at=DUE,
                payload={},
            )
        assert inserted is not None

        # Worker claims and the handler runs directly (NOT via the engine):
        async with UnitOfWork(sessionmaker) as uow:
            (row,) = await repository.claim_due(
                uow.session, now=DUE, limit=5, max_attempts=6, lease_seconds=120
            )
        claim = _claim_of(row)
        real_write = handlers_module.write_deduped_alerts
        write_calls = {"count": 0}

        async def hard_crash_write(sessions: Any, findings: list[Any], **kwargs: Any) -> Any:
            write_calls["count"] += 1
            if write_calls["count"] == 2:
                raise RuntimeError("process died")  # hard crash: nothing is recorded
            return await real_write(sessions, findings, **kwargs)

        monkeypatch.setattr(handlers_module, "write_deduped_alerts", hard_crash_write)
        # The handler runs standalone (self-managed transactions): a hard crash
        # means no record_failure, no completion - just process death.
        ctx = SelfManagedContext(
            claim=claim, clock=frozen_clock, sessions=sessionmaker, renew=_no_renew
        )
        with pytest.raises(RuntimeError, match="process died"):
            await handlers_module.ledger_verify(ctx)
        # Hard crash: NO record_failure ran -> the state map was never persisted.
        async with UnitOfWork(sessionmaker) as uow:
            row_after = await _fetch(uow.session, inserted.id)
            assert row_after is not None and row_after.status == "running"
            assert not (row_after.result or {}).get("state")  # progress is gone
            # only finding 1's alert committed before the crash
            assert (
                len(
                    await _audit_rows(
                        uow.session,
                        action="ledger.verify_mismatch",
                        entity_type="ledger_verification",
                    )
                )
                == 1
            )

        # Lease expiry recovers the action; the handler re-runs ALL operations.
        monkeypatch.setattr(handlers_module, "write_deduped_alerts", real_write)
        frozen_clock.advance(seconds=121)
        async with UnitOfWork(sessionmaker) as uow:
            requeued, exhausted = await service.recover_expired(
                uow.session, now=frozen_clock.now(), max_attempts=6, limit=50
            )
        assert (requeued, exhausted) == (1, [])
        frozen_clock.advance(seconds=30)
        engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
        await engine.tick()
        async with UnitOfWork(sessionmaker) as uow:
            row_after = await _fetch(uow.session, inserted.id)
            audits = await _audit_rows(
                uow.session, action="ledger.verify_mismatch", entity_type="ledger_verification"
            )
        assert row_after is not None and row_after.status == "done"
        # Exactly one logical alert per distinct finding despite the replay:
        # the durable audit content key suppressed finding 1 on the second run.
        assert len(audits) == 2
    finally:
        monkeypatch.undo()


async def _no_renew() -> bool:
    return True


async def test_concurrent_recurrence_materializers_create_one_occurrence(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Two instances materializing the same due occurrence concurrently create
    exactly one action row (unique logical_key decides the race)."""
    from app.modules.scheduler import recurrence

    registry = HandlerRegistry("test-recurrence-concurrent")

    async def done_handler(ctx: HandlerContext) -> HandlerResult:
        return ctx.done()

    registry.register(
        Handler(action_type="OTP_LOG_PURGE", mode=HandlerMode.TRANSACTIONAL, run=done_handler)
    )

    async def materialize() -> list[Any]:
        async with UnitOfWork(sessionmaker) as uow:
            created = await recurrence.materialize_due(
                uow.session, registry=registry, now=frozen_clock.now()
            )
        return list(created)

    first, second = await asyncio.gather(materialize(), materialize())
    created = [row for batch in (first, second) for row in batch]
    assert len(created) == 1
    assert created[0].logical_key.endswith(":v1")


async def _done_handler(ctx: HandlerContext) -> HandlerResult:
    return ctx.done()


async def test_failed_tick_does_not_extend_heartbeat(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A failed tick writes no heartbeat: readiness cannot be kept warm by
    crashing work."""
    registry = _marker_registry()
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity,
            generation=1,
            run_at=DUE,
            payload={},
        )
    redis = _FakeRedis()
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry, redis=redis)
    await engine.tick()  # healthy tick: heartbeat present
    assert PLANNED_HEARTBEAT_KEY in redis.store

    planted = redis.store[PLANNED_HEARTBEAT_KEY]
    monkeypatch = pytest.MonkeyPatch()

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("tick steps failing")

    monkeypatch.setattr(service, "recover_expired", boom)
    try:
        with pytest.raises(RuntimeError, match="tick steps failing"):
            await engine.tick()
    finally:
        monkeypatch.undo()
    # The failed tick never reached the heartbeat write.
    assert redis.store[PLANNED_HEARTBEAT_KEY] == planted


async def test_redis_unavailable_still_executes_committed_work(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A Redis outage degrades readiness signalling only: scheduled work still
    claims, executes and commits; no heartbeat is written."""

    class DownRedis:
        async def set(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("redis down")

    registry = _marker_registry()
    entity = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        await repository.insert_action(
            uow.session,
            logical_key=f"TEST_STALE_MARKER:demo:{entity}:v1",
            action_type="TEST_STALE_MARKER",
            entity_type="demo",
            entity_id=entity,
            generation=1,
            run_at=DUE,
            payload={},
        )
    engine = _engine(sessionmaker, test_settings, frozen_clock, registry, redis=DownRedis())
    stats = await engine.tick()  # must not raise
    assert stats["executed"] == 1
    assert await _marker_count(sessionmaker, entity) == 1  # committed work is unaffected


async def test_ledger_verify_real_persisted_fixture_evidence(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """LEDGER_VERIFY running REAL queries over REAL persisted fixtures (no
    monkeypatched findings): a valid state produces no false discrepancy, every
    finding class fires against its fixture, and the checks never repair (the
    ledger/tranche rows are byte-identical before and after)."""
    from app.modules.scheduler import handlers as handlers_module

    from tests.integration.test_migrations import _seed_ledger_prerequisites

    now = frozen_clock.now()

    async def run_checks() -> dict[str, Any]:
        claim = Claim(
            action_id=uuid.uuid4(),
            action_type="LEDGER_VERIFY",
            entity_type="recurring_occurrence",
            entity_id=uuid.uuid4(),
            logical_key="direct",
            payload={},
            lease_token=uuid.uuid4(),
            fencing_token=1,
            attempts=1,
            original_run_at=now,
        )
        ctx = SelfManagedContext(
            claim=claim, clock=frozen_clock, sessions=sessionmaker, renew=_no_renew
        )
        result = await handlers_module.ledger_verify(ctx)
        return result.result or {}

    async def add_tranche(
        assignment: uuid.UUID, work_day: uuid.UUID, *, amount: int, **fields: Any
    ) -> uuid.UUID:
        async with UnitOfWork(sessionmaker) as uow:
            tranche_id = (
                await uow.session.raw.execute(
                    text(
                        "INSERT INTO escrow_tranches "
                        "(assignment_id, work_day_id, kind, amount_paise, status, "
                        " released_to_worker_paise, refunded_to_employer_paise, "
                        " hold_until, funding_deadline, updated_at) "
                        "VALUES (:a, :w, 'topup', :amount, :status, 0, 0, "
                        " :hold, :funding, :updated) RETURNING id"
                    ),
                    {
                        "a": assignment,
                        "w": work_day,
                        "amount": amount,
                        "status": fields.get("status", "PENDING_FUNDING"),
                        "hold": fields.get("hold_until"),
                        "funding": fields.get("funding_deadline"),
                        "updated": fields.get("updated_at", now),
                    },
                )
            ).scalar_one()
        return uuid.UUID(str(tranche_id))

    async def add_group_with_entries(
        tranche: uuid.UUID,
        assignment: uuid.UUID,
        entries: list[tuple[str, str, int]],
        *,
        tag: str,
    ) -> uuid.UUID:
        async with UnitOfWork(sessionmaker) as uow:
            operation_id = (
                await uow.session.raw.execute(
                    text(
                        "INSERT INTO payment_operations "
                        "(tranche_id, assignment_id, kind, requested_amount_paise, "
                        " operation_key, provider) "
                        "VALUES (:t, :a, 'RELEASE', 1, :key, 'mock') RETURNING id"
                    ),
                    {"t": tranche, "a": assignment, "key": f"fixture-{tag}-{uuid.uuid4().hex}"},
                )
            ).scalar_one()
            group_id = (
                await uow.session.raw.execute(
                    text(
                        "INSERT INTO ledger_groups "
                        "(tranche_id, assignment_id, operation_id, operation_event_key, "
                        " currency, reason, status, occurred_at) "
                        "VALUES (:t, :a, :op, :event_key, 'INR', :reason, 'draft', :at) "
                        "RETURNING id"
                    ),
                    {
                        "t": tranche,
                        "a": assignment,
                        "op": operation_id,
                        "event_key": f"fixture-event-{tag}-{uuid.uuid4().hex}",
                        "reason": f"fixture:{tag}",
                        "at": now,
                    },
                )
            ).scalar_one()
            for line_no, (account, direction, amount) in enumerate(entries):
                await uow.session.raw.execute(
                    text(
                        "INSERT INTO ledger_entries "
                        "(entry_group_id, tranche_id, account, direction, amount_paise, "
                        " reason, line_no) "
                        "VALUES (:g, :t, :account, :direction, :amount, :reason, :line)"
                    ),
                    {
                        "g": group_id,
                        "t": tranche,
                        "account": account,
                        "direction": direction,
                        "amount": amount,
                        "reason": f"fixture:{tag}",
                        "line": line_no,
                    },
                )
            if sum(a for _, d, a in entries if d == "debit") == sum(
                a for _, d, a in entries if d == "credit"
            ):
                # The ledger schema only posts balanced, timestamped groups; the
                # deliberately unbalanced fixture stays in draft (checks scan entries).
                await uow.session.raw.execute(
                    text(
                        "UPDATE ledger_groups SET status = 'posted', posted_at = :at WHERE id = :g"
                    ),
                    {"g": group_id, "at": now},
                )
        return uuid.UUID(str(group_id))

    async def ledger_snapshot() -> list[Any]:
        async with UnitOfWork(sessionmaker) as uow:
            entries = (
                await uow.session.raw.execute(
                    text(
                        "SELECT entry_group_id, tranche_id, account, direction, "
                        "amount_paise, line_no FROM ledger_entries ORDER BY id"
                    )
                )
            ).all()
            tranches = (
                await uow.session.raw.execute(
                    text(
                        "SELECT id, status, amount_paise, released_to_worker_paise, "
                        "refunded_to_employer_paise FROM escrow_tranches ORDER BY id"
                    )
                )
            ).all()
        return [*entries, *tranches]

    # --- Real chain fixtures (identity -> job -> assignment -> work -> tranche).
    async with UnitOfWork(sessionmaker) as uow:
        seed = await _seed_ledger_prerequisites(uow.session.raw)
    assignment = seed["assignment_id"]
    work_day = seed["work_day_id"]
    tranche_1 = seed["tranche_id"]

    # Phase 1: a valid, balanced state produces NO discrepancy.
    await add_group_with_entries(
        tranche_1,
        assignment,
        [("ESCROW_HELD", "credit", 50000), ("EMPLOYER_PAID_IN", "debit", 50000)],
        tag="balanced",
    )
    report = await run_checks()
    assert report["findings"] == 0

    # Phase 2-5: real fixtures for each finding class.
    tranche_2 = await add_tranche(assignment, work_day, amount=50000)
    unbalanced_group = await add_group_with_entries(  # no ESCROW_HELD entries: only
        tranche_2,  # the per-group balance is violated on this fixture
        assignment,
        [("EMPLOYER_PAID_IN", "debit", 100), ("WORKER_PAYABLE", "credit", 50)],
        tag="unbalanced",
    )
    assert len({tranche_1, tranche_2, unbalanced_group}) == 3
    tranche_3 = await add_tranche(assignment, work_day, amount=50000)  # held=30000 != 50000
    await add_group_with_entries(
        tranche_3,
        assignment,
        [("ESCROW_HELD", "credit", 30000), ("EMPLOYER_PAID_IN", "debit", 30000)],
        tag="mismatch",
    )
    tranche_4 = await add_tranche(  # stuck RELEASING beyond the 30-minute deadline
        assignment,
        work_day,
        amount=50000,
        status="RELEASING",
        updated_at=now - dt.timedelta(minutes=45),
    )
    tranche_5 = await add_tranche(  # hold expiring within the 24-hour window
        assignment, work_day, amount=50000, status="FUNDED", hold_until=now + dt.timedelta(hours=12)
    )
    assert len({tranche_3, tranche_4, tranche_5}) == 3  # one fixture per finding class

    # Subject-level evidence straight from the real queries: each fixture
    # produces exactly its expected finding kind on its own subject.
    findings = await handlers_module._ledger_findings(sessionmaker, now)
    by_subject = {str(f.subject): f.kind for f in findings}
    assert by_subject[str(unbalanced_group)] == "unbalanced_group"
    assert by_subject[str(tranche_3)] == "tranche_total_mismatch"
    assert by_subject[str(tranche_4)] == "stuck_tranche"
    assert by_subject[str(tranche_5)] == "hold_expiring"

    before = await ledger_snapshot()
    report = await run_checks()
    assert report["findings"] == 4

    async with UnitOfWork(sessionmaker) as uow:
        audits = await _audit_rows(
            uow.session, action="ledger.verify_mismatch", entity_type="ledger_verification"
        )
    kinds = sorted(str((audit.after or {}).get("kind")) for audit in audits)
    assert kinds == [
        "hold_expiring",
        "stuck_tranche",
        "tranche_total_mismatch",
        "unbalanced_group",
    ]  # each fixed finding kind fired exactly once against its real fixture

    # The checks never repair: ledger and tranche state is byte-identical.
    after = await ledger_snapshot()
    assert before == after

    # A repeat run dedupes on the durable content key: no second alert.
    report = await run_checks()
    assert report["findings"] == 4
    async with UnitOfWork(sessionmaker) as uow:
        audits = await _audit_rows(
            uow.session, action="ledger.verify_mismatch", entity_type="ledger_verification"
        )
    assert len(audits) == 4


# ==========================================================================
# Merge-gate evidence: real producers, retention/OTP boundaries.
# ==========================================================================


class _NoAutoRegistry:
    async def get_fresh(self, key: str) -> int | bool:
        return {"MIN_AGE_YEARS": 18, "MAX_TRADES_PER_WORKER": 3, "AUTO_APPROVE_ENABLED": False}[key]


async def _submit_for_review(
    sessionmaker: Any, clock: Any, settings: Any
) -> tuple[Any, dict[str, Any]]:
    """Drive a REAL Prompt 05 submission through the review path (auto-approve
    disabled) exactly as production does it."""
    from app.modules.users.service import ProfileService

    from tests.integration.test_profiles_verification import grant as grant_consents
    from tests.integration.test_profiles_verification import setup as profile_setup

    svc = ProfileService(sessionmaker, clock, settings, _NoAutoRegistry())
    user, _other, refs = await profile_setup(sessionmaker, clock)
    await svc.add_role(user, "worker")
    await svc.declare_adult(user, dt.date(2000, 1, 1))
    await svc.update_profile(
        user,
        "worker",
        {
            "full_name": "Scheduler Gate Worker",
            "state_id": refs["state_id"],
            "district_id": refs["district_id"],
            "block_id": refs["block_id"],
            "experience_years": 2,
        },
    )
    await svc.set_trades(user, [refs["trade"]], refs["trade"])
    await svc.update_me(user, "en", None, {"language"})
    await grant_consents(svc, user, "worker")
    outcome = await svc.submit(user, "worker")
    return user, outcome


async def test_real_submission_schedules_sla_actions_atomically(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A real submission through the Prompt 05 service schedules both approval
    SLA timers in the same transaction, anchored to the exact submission time."""
    submitted_at = frozen_clock.now()
    _user, outcome = await _submit_for_review(sessionmaker, frozen_clock, test_settings)
    assert outcome["status"] == "under_review"
    request_id = uuid.UUID(outcome["request_id"])

    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_id == request_id)
                )
            )
            .scalars()
            .all()
        )
    by_type = {row.action_type: row for row in rows}
    assert set(by_type) == {"APPROVAL_QUEUE_SLA_20H", "APPROVAL_QUEUE_SLA_24H"}
    assert by_type["APPROVAL_QUEUE_SLA_20H"].run_at == submitted_at + dt.timedelta(hours=20)
    assert by_type["APPROVAL_QUEUE_SLA_24H"].run_at == submitted_at + dt.timedelta(hours=24)
    for row in rows:
        assert row.original_run_at == row.run_at  # exact producer boundary
        assert row.entity_type == "approval_request"
        assert row.logical_key == f"{row.action_type}:approval_request:{request_id}:v1"
        assert (row.payload or {}).get("submitted_at") == submitted_at.isoformat()
        assert row.status == "pending"


async def test_sla_producer_failure_rolls_back_the_entire_submission(
    sessionmaker: Any,
    test_settings: Any,
    truncate_tables: None,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If one SLA schedule write fails, the submission rolls back with it:
    no approval request and no orphaned timers are left behind."""
    from app.modules.scheduler.service import schedule as real_schedule

    calls = {"n": 0}

    async def flaky_schedule(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RetryableInfraError("simulated scheduler write failure")
        return await real_schedule(*args, **kwargs)

    monkeypatch.setattr(service, "schedule", flaky_schedule)
    with pytest.raises(RetryableInfraError, match="simulated scheduler write failure"):
        await _submit_for_review(sessionmaker, frozen_clock, test_settings)

    async with UnitOfWork(sessionmaker) as uow:
        actions = (await uow.session.raw.execute(select(ScheduledAction))).scalars().all()
        requests = (await uow.session.raw.execute(select(ApprovalRequest))).scalars().all()
    assert list(actions) == []  # the first timer rolled back with the submission
    assert list(requests) == []  # no approval request without its durable timers


async def test_otp_purge_boundary_and_security_state_preserved(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """OTP purge is a strict 30-day cutoff on otp_events only: the exact
    boundary row survives, older rows go, and no other security state is
    touched (challenges, sessions and lockout state stay untouched)."""
    from app.db.models.identity import AuthSession

    now = frozen_clock.now()
    cutoff = now - dt.timedelta(days=30)
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            AuthSession(
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash="f" * 64,
                auth_method="otp",
                issued_at=now,
                expires_at=now + dt.timedelta(days=30),
            )
        )
        uow.session.raw.add_all(
            [
                OTPEvent(
                    phone_hash="keep-exact",
                    purpose="login",
                    channel="sms",
                    status="sent",
                    created_at=cutoff,
                ),
                OTPEvent(
                    phone_hash="keep-recent",
                    purpose="login",
                    channel="sms",
                    status="sent",
                    created_at=now - dt.timedelta(days=29),
                ),
                OTPEvent(
                    phone_hash="drop-old",
                    purpose="login",
                    channel="sms",
                    status="sent",
                    created_at=cutoff - dt.timedelta(seconds=1),
                ),
            ]
        )
        await uow.session.flush()

    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="OTP_LOG_PURGE:daily:2026-01-01:v1",
            action_type="OTP_LOG_PURGE",
            entity_type="recurring_occurrence",
            entity_id=uuid.uuid4(),
            generation=1,
            run_at=DUE,
            payload={},
        )
    assert inserted is not None
    engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
    await engine.tick()  # claims and executes the OTP_LOG_PURGE occurrence

    async with UnitOfWork(sessionmaker) as uow:
        events = list((await uow.session.raw.execute(select(OTPEvent))).scalars().all())
        auth_rows = list((await uow.session.raw.execute(select(AuthSession))).scalars().all())
    assert sorted(row.phone_hash for row in events) == ["keep-exact", "keep-recent"]
    assert len(auth_rows) == 1  # active security state untouched by the historical purge


async def test_retention_preserves_uncertain_evidence_and_recent_rows(
    sessionmaker: Any, test_settings: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """12-month retention is a fixed 365-day interval (not calendar months) with
    a strict cutoff. It removes only notifications whose delivery is PROVEN
    safe to remove (clean final state, no outcome, no provider receipt):
    recent rows, uncertain outcomes, queued deliveries, provider evidence and
    the exact boundary row all survive; dedupe identity stays enforced."""
    from sqlalchemy.exc import IntegrityError

    now = frozen_clock.now()
    cutoff = now - dt.timedelta(days=365)
    user_id = uuid.uuid4()
    await _insert_user(sessionmaker, user_id)

    specs = [
        # (key, created, delivery status, outcome, provider_message_id, expect_purged)
        ("k-drop", cutoff - dt.timedelta(days=1), "delivered", None, None, True),
        ("k-queued", cutoff - dt.timedelta(days=1), "queued", None, None, False),
        ("k-evidence", cutoff - dt.timedelta(days=1), "delivered", None, "pm-receipt-1", False),
        ("k-outcome", cutoff - dt.timedelta(days=1), "delivered", "uncertain", None, False),
        ("k-exact", cutoff, "delivered", None, None, False),
        ("k-recent", now - dt.timedelta(days=1), "delivered", None, None, False),
    ]

    async def seed() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            for seq, (key, created, status, outcome, provider_id, _) in enumerate(specs, start=1):
                note = Notification(
                    user_id=user_id,
                    notification_type="account_approved",
                    title_code="t",
                    body_code="b",
                    params={},
                    language="en",
                    template_version=1,
                    rendered_title="t",
                    rendered_body="b",
                    stream_seq=seq,
                    dedupe_key=key,
                    created_at=created,
                )
                uow.session.raw.add(note)
                await uow.session.flush()
                uow.session.raw.add(
                    NotificationDelivery(
                        notification_id=note.id,
                        channel="in_app",
                        status=status,
                        outcome=outcome,
                        provider_message_id=provider_id,
                        operation_key=f"{key}:in_app",
                        created_at=created,
                    )
                )
            await uow.session.flush()

    await seed()

    async def snapshot() -> tuple[list[str], int]:
        async with UnitOfWork(sessionmaker) as uow:
            keys = sorted(
                str(row.dedupe_key)
                for row in (await uow.session.raw.execute(select(Notification))).scalars()
            )
            deliveries = len(
                list((await uow.session.raw.execute(select(NotificationDelivery))).scalars())
            )
        return keys, deliveries

    async def run_retention() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            inserted = await repository.insert_action(
                uow.session,
                logical_key=f"RETENTION_JOBS:daily:2026-01-01:v{retention_runs['n']}",
                action_type="RETENTION_JOBS",
                entity_type="recurring_occurrence",
                entity_id=uuid.uuid4(),
                generation=1,
                run_at=DUE,
                payload={},
            )
        assert inserted is not None
        engine = _engine(sessionmaker, test_settings, frozen_clock, production_registry())
        await engine.tick()  # claims and executes the RETENTION_JOBS occurrence

    keys_before, deliveries_before = await snapshot()
    assert len(keys_before) == 6
    retention_runs = {"n": 1}
    await run_retention()
    keys_after, deliveries_after = await snapshot()
    expected = sorted(key for key, _, _, _, _, purged in specs if not purged)
    assert keys_after == expected  # strict 365-day cutoff + evidence/uncertainty preserved
    assert deliveries_before - deliveries_after == 1  # only the proven-safe delivery went

    # Dedupe identity is still enforced for surviving rows.
    with pytest.raises(IntegrityError):
        async with UnitOfWork(sessionmaker) as uow:
            uow.session.raw.add(
                Notification(
                    user_id=user_id,
                    notification_type="account_approved",
                    title_code="t",
                    body_code="b",
                    params={},
                    language="en",
                    template_version=1,
                    rendered_title="t",
                    rendered_body="b",
                    stream_seq=99,
                    dedupe_key="k-recent",
                    created_at=now,
                )
            )
            await uow.session.flush()
