"""Prompt 11 §34 items 6-7: feed interest, quota, and batching on real data.

The append-only ``job_interest_events`` history is the accounting authority:
activations consume quota, withdrawals never refund, replay never consumes.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import NotFound, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.jobs import JobInterest, JobInterestEvent
from app.db.models.trust_ops import ScheduledAction
from app.modules.discovery.service import (
    EVENT_INTEREST_BATCH,
    EVENT_INTEREST_RECEIVED,
    INTEREST_BATCH_SUMMARY,
    INTEREST_WINDOW_ENTITY,
    DiscoveryService,
    FeatureDisabled,
    batch_windows,
    window_identity,
)
from app.modules.jobs.service import JobService, Principal
from sqlalchemy import select

from tests.integration.discovery_support import (
    StubSettings,
    claim_and_run,
    make_worker_profile,
    outbox_events,
)
from tests.integration.jobs_support import job_create_body, make_employer, reference_data

NOW = dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC)

pytestmark = pytest.mark.integration


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set(self, now: dt.datetime) -> None:
        self._now = now

    async def sleep(self, seconds: float) -> None:
        return None


async def _open_job(
    sessionmaker: Any, refs: dict[str, uuid.UUID], now: dt.datetime
) -> tuple[uuid.UUID, uuid.UUID]:
    """(job_id, employer_user_id)."""
    user_id, _sid = await make_employer(sessionmaker, now=now, refs=refs)
    svc = JobService(sessionmaker, Clock(now), StubSettings())
    principal = Principal(user_id=user_id, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        created = await svc.create(uow.session, principal=principal, body=job_create_body(refs))
    return uuid.UUID(created["job"]["id"]), user_id


async def _interest_rows(sessionmaker: Any, job_id: uuid.UUID) -> list[JobInterest]:
    async with UnitOfWork(sessionmaker) as uow:
        result = list(
            (
                await uow.session.execute(select(JobInterest).where(JobInterest.job_id == job_id))
            ).scalars()
        )

    return result


async def _event_rows(sessionmaker: Any, job_id: uuid.UUID) -> list[JobInterestEvent]:
    async with UnitOfWork(sessionmaker) as uow:
        result = list(
            (
                await uow.session.execute(
                    select(JobInterestEvent)
                    .where(JobInterestEvent.job_id == job_id)
                    .order_by(JobInterestEvent.created_at, JobInterestEvent.id)
                )
            ).scalars()
        )

    return result


async def _summary_actions(sessionmaker: Any) -> list[ScheduledAction]:
    async with UnitOfWork(sessionmaker) as uow:
        result = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(
                        ScheduledAction.action_type == INTEREST_BATCH_SUMMARY
                    )
                )
            ).scalars()
        )

    return result


# ---------------------------------------------------------------------------
# §34 item 6: POST / DELETE interest + reactivation
# ---------------------------------------------------------------------------


async def test_interest_post_is_idempotent_and_reactivation_appends_history(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    job_id, _employer = await _open_job(sessionmaker, refs, NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    svc = DiscoveryService(sessionmaker, clock, StubSettings(WORKER_BROWSE_ENABLED=True))

    async with UnitOfWork(sessionmaker) as uow:
        ack = await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=NOW)
    assert ack == {"job_id": str(job_id), "status": "ACTIVE", "is_available": True}

    rows = await _interest_rows(sessionmaker, job_id)
    assert [(r.worker_id, r.status) for r in rows] == [(worker, "ACTIVE")]
    events = await _event_rows(sessionmaker, job_id)
    assert [(e.from_status, e.to_status) for e in events] == [(None, "ACTIVE")]

    # Idempotent re-post: no second row, no second history occurrence.
    async with UnitOfWork(sessionmaker) as uow:
        ack = await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=NOW)
    assert ack["status"] == "ACTIVE"
    assert len(await _event_rows(sessionmaker, job_id)) == 1

    # Withdrawal appends ACTIVE -> WITHDRAWN; double withdrawal is idempotent.
    async with UnitOfWork(sessionmaker) as uow:
        ack = await svc.withdraw_interest(
            uow.session,
            worker_user_id=worker,
            job_id=job_id,
            now=NOW + dt.timedelta(minutes=1),
        )
    assert ack["status"] == "WITHDRAWN"
    async with UnitOfWork(sessionmaker) as uow:
        ack = await svc.withdraw_interest(
            uow.session,
            worker_user_id=worker,
            job_id=job_id,
            now=NOW + dt.timedelta(minutes=2),
        )
    assert ack["status"] == "WITHDRAWN"
    events = await _event_rows(sessionmaker, job_id)
    assert [(e.from_status, e.to_status) for e in events] == [
        (None, "ACTIVE"),
        ("ACTIVE", "WITHDRAWN"),
    ]

    # Eligible reactivation is durable: one row flips back, history appends
    # the explicit WITHDRAWN -> ACTIVE occurrence (U-9).
    async with UnitOfWork(sessionmaker) as uow:
        ack = await svc.express_interest(
            uow.session,
            worker_user_id=worker,
            job_id=job_id,
            now=NOW + dt.timedelta(minutes=3),
        )
    assert ack["status"] == "ACTIVE"
    rows = await _interest_rows(sessionmaker, job_id)
    assert [(r.worker_id, r.status) for r in rows] == [(worker, "ACTIVE")]
    events = await _event_rows(sessionmaker, job_id)
    assert [(e.from_status, e.to_status) for e in events] == [
        (None, "ACTIVE"),
        ("ACTIVE", "WITHDRAWN"),
        ("WITHDRAWN", "ACTIVE"),
    ]


async def test_withdrawal_never_requires_browsing_but_new_interest_does(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """WORKER_BROWSE_ENABLED=False refuses POSTs structurally (U-5)."""
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    job_id, _employer = await _open_job(sessionmaker, refs, NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)

    on = DiscoveryService(sessionmaker, clock, StubSettings(WORKER_BROWSE_ENABLED=True))
    async with UnitOfWork(sessionmaker) as uow:
        await on.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=NOW)

    off = DiscoveryService(sessionmaker, clock, StubSettings(WORKER_BROWSE_ENABLED=False))
    with pytest.raises(FeatureDisabled) as refused:
        async with UnitOfWork(sessionmaker) as uow:
            await off.express_interest(
                uow.session,
                worker_user_id=worker,
                job_id=job_id,
                now=NOW + dt.timedelta(minutes=1),
            )
    assert refused.value.code == "FEATURE_DISABLED"

    # Withdrawal must stay possible while browsing is off.
    async with UnitOfWork(sessionmaker) as uow:
        ack = await off.withdraw_interest(
            uow.session,
            worker_user_id=worker,
            job_id=job_id,
            now=NOW + dt.timedelta(minutes=2),
        )
    assert ack["status"] == "WITHDRAWN"

    # Deleting a never-expressed interest is a structured 404.
    other_worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    with pytest.raises(NotFound):
        async with UnitOfWork(sessionmaker) as uow:
            await off.withdraw_interest(
                uow.session,
                worker_user_id=other_worker,
                job_id=job_id,
                now=NOW + dt.timedelta(minutes=3),
            )


async def test_daily_quota_counts_activation_occurrences_and_never_refunds(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """The quota consumes per activation; withdrawal does not refund it."""
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    job_id, _employer = await _open_job(sessionmaker, refs, NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    svc = DiscoveryService(
        sessionmaker,
        clock,
        StubSettings(WORKER_BROWSE_ENABLED=True, INTERESTS_PER_WORKER_PER_DAY=2),
    )

    t = NOW
    async with UnitOfWork(sessionmaker) as uow:
        await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=t)
    t += dt.timedelta(minutes=1)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.withdraw_interest(uow.session, worker_user_id=worker, job_id=job_id, now=t)
    t += dt.timedelta(minutes=1)
    # Reactivation consumes the second occurrence.
    async with UnitOfWork(sessionmaker) as uow:
        await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=t)
    t += dt.timedelta(minutes=1)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.withdraw_interest(uow.session, worker_user_id=worker, job_id=job_id, now=t)

    # Third activation of the IST day breaches the quota of 2: the withdrawal
    # in between refunded nothing (append-only accounting).
    t += dt.timedelta(minutes=1)
    with pytest.raises(ValidationFailed) as refused:
        async with UnitOfWork(sessionmaker) as uow:
            await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=t)
    details = refused.value.details or {}
    assert details["reason"] == "interest_daily_quota_reached"
    assert details["limit"] == 2
    events = await _event_rows(sessionmaker, job_id)
    activations = [e for e in events if e.to_status == "ACTIVE"]
    assert len(activations) == 2
    assert [(e.from_status, e.to_status) for e in events] == [
        (None, "ACTIVE"),
        ("ACTIVE", "WITHDRAWN"),
        ("WITHDRAWN", "ACTIVE"),
        ("ACTIVE", "WITHDRAWN"),
    ]


# ---------------------------------------------------------------------------
# §34 item 7: batching
# ---------------------------------------------------------------------------


async def test_three_individual_alerts_then_one_window_summary(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """U-10: first three distinct firsts alert alone; the fourth schedules one
    durable summary for the window end; later in-window events add nothing."""
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    job_id, employer = await _open_job(sessionmaker, refs, NOW)
    svc = DiscoveryService(sessionmaker, clock, StubSettings(WORKER_BROWSE_ENABLED=True))
    workers = [await make_worker_profile(sessionmaker, now=NOW, refs=refs) for _ in range(5)]

    for index, worker in enumerate(workers[:4]):
        async with UnitOfWork(sessionmaker) as uow:
            await svc.express_interest(
                uow.session,
                worker_user_id=worker,
                job_id=job_id,
                now=NOW + dt.timedelta(seconds=index),
            )

    received = await outbox_events(sessionmaker, event_type=EVENT_INTEREST_RECEIVED)
    assert sorted(e.event_key for e in received) == sorted(
        f"{EVENT_INTEREST_RECEIVED}:{job_id}:{worker}:{int(NOW.timestamp())}"
        for worker in workers[:3]
    )
    actions = await _summary_actions(sessionmaker)
    assert len(actions) == 1
    window_end = NOW + dt.timedelta(seconds=600)
    assert actions[0].run_at == window_end
    assert actions[0].entity_type == INTEREST_WINDOW_ENTITY
    assert actions[0].entity_id == window_identity(job_id, NOW)
    assert dict(actions[0].payload or {})["job_id"] == str(job_id)

    # A fifth distinct first inside the window adds nothing durable.
    async with UnitOfWork(sessionmaker) as uow:
        await svc.express_interest(
            uow.session,
            worker_user_id=workers[4],
            job_id=job_id,
            now=NOW + dt.timedelta(seconds=10),
        )
    assert len(await outbox_events(sessionmaker, event_type=EVENT_INTEREST_RECEIVED)) == 3
    assert len(await _summary_actions(sessionmaker)) == 1

    # At the window end the handler emits exactly one summary notification
    # with count = distinct activations - 3.
    clock.set(window_end + dt.timedelta(seconds=1))
    outcome = await claim_and_run(
        sessionmaker,
        clock,
        action_type=INTEREST_BATCH_SUMMARY,
        entity_id=window_identity(job_id, NOW),
    )
    assert outcome["count"] == 2
    batch_events = await outbox_events(sessionmaker, event_type=EVENT_INTEREST_BATCH)
    assert len(batch_events) == 1
    assert batch_events[0].event_key == (f"{EVENT_INTEREST_BATCH}:{job_id}:{int(NOW.timestamp())}")
    assert dict(batch_events[0].payload or {})["count"] == 2
    assert dict(batch_events[0].payload or {})["user_id"] == str(employer)


async def test_batch_summary_is_a_noop_for_terminal_jobs_and_empty_windows(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from app.modules.discovery.service import trigger_match_blast  # noqa: F401  (import sanity)
    from app.modules.jobs.schemas import JobCancel, ReasonCode

    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    job_id, _employer = await _open_job(sessionmaker, refs, NOW)
    svc = DiscoveryService(sessionmaker, clock, StubSettings(WORKER_BROWSE_ENABLED=True))
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)

    # A window with fewer than four distinct firsts schedules no summary at
    # all; if one is somehow claimable for it, the handler is an explicit noop.
    async with UnitOfWork(sessionmaker) as uow:
        await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_id, now=NOW)
    assert await _summary_actions(sessionmaker) == []

    from app.modules.scheduler import service as scheduler

    empty_start = NOW - dt.timedelta(hours=2)
    async with UnitOfWork(sessionmaker) as uow:
        await scheduler.schedule(
            uow.session,
            action_type=INTEREST_BATCH_SUMMARY,
            entity_type=INTEREST_WINDOW_ENTITY,
            entity_id=window_identity(job_id, empty_start),
            run_at=empty_start + dt.timedelta(seconds=600),
            payload={
                "job_id": str(job_id),
                "window_start": empty_start.isoformat(),
                "window_end": (empty_start + dt.timedelta(seconds=600)).isoformat(),
            },
            generation=1,
        )
    clock.set(NOW)
    outcome = await claim_and_run(
        sessionmaker,
        clock,
        action_type=INTEREST_BATCH_SUMMARY,
        entity_id=window_identity(job_id, empty_start),
    )
    assert outcome == {"noop": "nothing_beyond_individual_alerts"}

    # A terminal job must not receive an obsolete alert.
    job_svc = JobService(sessionmaker, clock, StubSettings())
    principal = Principal(user_id=_employer, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        await job_svc.cancel(
            uow.session,
            principal=principal,
            job_id=job_id,
            body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED),
        )
    future_start = NOW - dt.timedelta(minutes=10)
    async with UnitOfWork(sessionmaker) as uow:
        await scheduler.schedule(
            uow.session,
            action_type=INTEREST_BATCH_SUMMARY,
            entity_type=INTEREST_WINDOW_ENTITY,
            entity_id=window_identity(job_id, future_start),
            run_at=NOW + dt.timedelta(seconds=600),
            payload={
                "job_id": str(job_id),
                "window_start": future_start.isoformat(),
                "window_end": (future_start + dt.timedelta(seconds=600)).isoformat(),
            },
            generation=1,
        )
    clock.set(NOW + dt.timedelta(seconds=601))
    outcome = await claim_and_run(
        sessionmaker,
        clock,
        action_type=INTEREST_BATCH_SUMMARY,
        entity_id=window_identity(job_id, future_start),
    )
    assert outcome == {"noop": "job_not_open"}
    assert await outbox_events(sessionmaker, event_type=EVENT_INTEREST_BATCH) == []


def test_batch_windows_are_half_open_and_window_identity_is_deterministic() -> None:
    """[t0, t0+600s): t0+599s groups with t0; t0+600s starts the next window."""

    def event(at: dt.datetime) -> JobInterestEvent:
        return JobInterestEvent(
            id=uuid.uuid4(),
            job_id=uuid.uuid4(),
            worker_id=uuid.uuid4(),
            from_status=None,
            to_status="ACTIVE",
            created_at=at,
        )

    t0 = NOW
    job_id = uuid.uuid4()
    e1, e2, e3 = (
        event(t0),
        event(t0 + dt.timedelta(seconds=599)),
        event(t0 + dt.timedelta(seconds=600)),
    )
    windows = batch_windows([e1, e2, e3])
    assert len(windows) == 2
    assert windows[0][0] == t0
    assert [e.id for e in windows[0][1]] == [e1.id, e2.id]
    assert windows[1][0] == t0 + dt.timedelta(seconds=600)
    assert [e.id for e in windows[1][1]] == [e3.id]

    first = window_identity(job_id, t0)
    assert first == window_identity(job_id, t0)
    assert first != window_identity(job_id, t0 + dt.timedelta(seconds=600))


# ---------------------------------------------------------------------------
# Concurrency: the durable quota is safe against two real transactions
# ---------------------------------------------------------------------------
#
# Sequential calls are never presented as concurrency evidence. Each test below
# opens independent connections; the synchronization condition is the real
# PostgreSQL lock wait, exactly as the Prompt 10 concurrency regressions do.


async def _activation_count(sessionmaker: Any, worker: uuid.UUID) -> int:
    """Count one worker's durable activation occurrences (parameterized)."""
    from sqlalchemy import text

    async with UnitOfWork(sessionmaker) as uow:
        value = await uow.session.scalar(
            text("SELECT count(*) FROM job_interest_events WHERE worker_id = :w"),
            {"w": worker},
        )
    return int(value or 0)


async def _wait_for_lock_wait(sessionmaker: Any, *, budget_seconds: float = 15.0) -> None:
    """Block until another backend is demonstrably waiting on a PostgreSQL lock."""
    import asyncio

    from sqlalchemy import text

    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    while True:
        async with UnitOfWork(sessionmaker) as uow:
            waiting = await uow.session.scalar(
                text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid != pg_backend_pid()")
            )
        if int(waiting or 0) > 0:
            return
        if loop.time() >= deadline:
            raise AssertionError("expected a PostgreSQL lock wait; none appeared")
        await asyncio.sleep(0.01)


async def test_concurrent_activations_never_exceed_the_worker_daily_quota(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Two real transactions race for the last quota occurrence.

    Worker W may activate once per IST day. Two *different* jobs are activated
    concurrently from independent sessions. The worker-chain row lock serializes
    them, so exactly one activation commits and the other is refused with the
    binding quota error. The committed activation history is the authority:
    exactly one occurrence row exists, and it is never refunded.
    """
    import asyncio

    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    job_a, _ea = await _open_job(sessionmaker, refs, NOW)
    job_b, _eb = await _open_job(sessionmaker, refs, NOW)
    # Exactly one activation is allowed today.
    svc = DiscoveryService(
        sessionmaker,
        clock,
        StubSettings(WORKER_BROWSE_ENABLED=True, INTERESTS_PER_WORKER_PER_DAY=1),
    )

    first_holds_lock = asyncio.Event()
    release_first = asyncio.Event()

    async def first() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_a, now=NOW)
            first_holds_lock.set()
            # Hold the worker-chain lock while the second tries to enter.
            await release_first.wait()

    async def second() -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            return await svc.express_interest(
                uow.session, worker_user_id=worker, job_id=job_b, now=NOW
            )

    task_first = asyncio.create_task(first())
    task_second: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(first_holds_lock.wait(), timeout=15)
        task_second = asyncio.create_task(second())
        # The synchronization condition IS the observable under test: this
        # raises if no backend is ever seen waiting on a PostgreSQL lock.
        await _wait_for_lock_wait(sessionmaker)
        assert not task_second.done(), "the second activation must be blocked on the worker lock"
        assert not task_second.cancelled()
    finally:
        release_first.set()
        await asyncio.wait_for(task_first, timeout=15)

    assert task_second is not None
    with pytest.raises(ValidationFailed) as exc:
        await task_second
    assert exc.value.details["reason"] == "interest_daily_quota_reached"
    assert exc.value.details["limit"] == 1

    # Committed outcome: exactly one activation occurrence, never two.
    assert await _activation_count(sessionmaker, worker) == 1


async def test_failed_activation_transaction_consumes_no_durable_quota(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A rolled-back activation leaves no history and no quota consumption.

    The quota is counted from ``job_interest_events``; if the owning transaction
    fails, the occurrence must vanish with it, so the worker's next genuine
    activation is still permitted.
    """
    from app.core.uow import UnitOfWork as _UoW

    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    job_a, _ea = await _open_job(sessionmaker, refs, NOW)
    job_b, _eb = await _open_job(sessionmaker, refs, NOW)
    svc = DiscoveryService(
        sessionmaker,
        clock,
        StubSettings(WORKER_BROWSE_ENABLED=True, INTERESTS_PER_WORKER_PER_DAY=1),
    )

    class BoomError(RuntimeError):
        pass

    with pytest.raises(BoomError):
        async with _UoW(sessionmaker) as uow:
            await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_a, now=NOW)
            raise BoomError()

    assert await _activation_count(sessionmaker, worker) == 0

    # The quota is still fully available to a later genuine activation.
    async with _UoW(sessionmaker) as uow:
        await svc.express_interest(uow.session, worker_user_id=worker, job_id=job_b, now=NOW)
    assert await _activation_count(sessionmaker, worker) == 1
