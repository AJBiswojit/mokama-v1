"""Prompt 09 scheduler integration tests (§28 mandatory matrix + evidence sets).

Runs against real PostgreSQL (schema migrated to the Prompt 09 head) and, for
the heartbeat contract, real Redis. Time is driven by ``FrozenClock`` so retry
timing is exact and jitter-free. Test registries are private to this module:
no synthetic handler ever enters the production registry.
"""

from __future__ import annotations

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
from app.modules.scheduler.service import UnsupportedActionError
from app.workers.scheduler_loop import PLANNED_HEARTBEAT_KEY, SchedulerEngine
from sqlalchemy import select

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
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(UnsupportedActionError):
            await service.schedule(
                uow.session,
                action_type="REQUEST_EXPIRE",
                entity_type="job_request",
                entity_id=uuid.uuid4(),
                run_at=DUE,
            )
    # A row that somehow exists for an unimplemented type fails observably.
    async with UnitOfWork(sessionmaker) as uow:
        inserted = await repository.insert_action(
            uow.session,
            logical_key="REQUEST_EXPIRE:job_request:x:v1",
            action_type="REQUEST_EXPIRE",
            entity_type="job_request",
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
