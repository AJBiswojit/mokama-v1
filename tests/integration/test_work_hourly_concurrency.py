"""Prompt 16 §8: hourly concurrency on independent PostgreSQL transactions.

Every race below runs two (or three) real connections against the shared test
database. Each asserts a single monetary/honour effect, a coherent final state
and — where money is involved — principal conservation.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.payments import (
    ExternalPaymentRecord,
    PaymentOperation,
)
from app.db.models.trust_ops import HonourEvent
from app.db.models.work import HourlySession
from app.modules.payments import cancellation as pay_cancellation
from app.modules.payments import service as pay_service
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.work import handlers as work_handlers
from app.modules.work import hourly_lifecycle
from sqlalchemy import select, text

from tests.integration.test_work_hourly_execution import (
    START,
    _rows,
    _seed_hourly,
    _settings,
    _tranche_ops,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolate(truncate_tables: None) -> None:
    return None


# Safety net for condition waits only (never a timing assumption): a passing run
# proceeds as soon as the condition holds; this bound merely prevents an infinite hang.
_SAFETY_BOUND_SECONDS = 60


class _Clock:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now


async def _run_work_handler(sessionmaker: Any, clock: Any, fn: Any, entity_id: uuid.UUID) -> Any:
    from types import SimpleNamespace

    from app.modules.scheduler.contracts import HandlerResult

    async def _fence() -> bool:
        return True

    async with UnitOfWork(sessionmaker) as uow:
        ctx = SimpleNamespace(
            session=uow.session,
            clock=clock,
            settings=_settings(),
            claim=SimpleNamespace(action_type=fn.__name__, entity_id=entity_id, payload={}),
            fence=_fence,
            done=lambda **result: HandlerResult(result=result),
            noop=lambda note: HandlerResult(result={"noop": note}, noop=True),
        )
        return await fn(ctx)


async def _session(sessionmaker: Any, session_id: uuid.UUID) -> HourlySession:
    row: HourlySession
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
    return row


async def _assert_held_for_settlement(sessionmaker: Any, session_id: uuid.UUID) -> None:
    """The principal is held: no operation moved money, and the guarantee is evidenced."""
    from app.db.models.work import HourlySessionEvent

    assert await _tranche_ops(sessionmaker, session_id) == []
    async with UnitOfWork(sessionmaker) as uow:
        hold = (
            await uow.session.execute(
                select(HourlySessionEvent).where(
                    HourlySessionEvent.session_id == session_id,
                    HourlySessionEvent.reason == "employer_cancel_compensation_hold",
                )
            )
        ).scalar_one()
    assert hold.evidence["obligation_paise"] == 10_000
    assert hold.evidence["total_earned_paise"] == 0  # recorded before clock-out


async def _settle_at_deadline(
    sessionmaker: Any, session_id: uuid.UUID, clocked_out_at: dt.datetime
) -> None:
    """Existing approval path after the attendance is resolved (AUTO_APPROVE timer)."""
    deadline = clocked_out_at + dt.timedelta(hours=24)
    result = await _run_work_handler(
        sessionmaker, _Clock(deadline), work_handlers.auto_approve, session_id
    )
    assert (result.result or {}).get("status") == "AUTO_APPROVED", result.result


async def _run_held(
    sessionmaker: Any,
    op: Any,
    entered: asyncio.Event,
    release: asyncio.Event,
    pid_out: dict[str, int],
) -> str:
    """Run ``op`` in one real transaction and keep it open (locks held) until released.

    The release bound equals the observer's bound, so a slow observer can never see the
    holder roll back underneath it. A timeout is reported as its own outcome.
    """
    try:
        async with UnitOfWork(sessionmaker) as uow:
            pid_out["pid"] = int(await uow.session.scalar(text("SELECT pg_backend_pid()")))
            await op(uow.session)
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=_SAFETY_BOUND_SECONDS)
        return "committed"
    except Conflict:
        return "conflict"
    except TimeoutError:
        return "released_by_timeout"
    finally:
        entered.set()


async def _run_plain(sessionmaker: Any, op: Any) -> str:
    try:
        async with UnitOfWork(sessionmaker) as uow:
            await op(uow.session)
        return "committed"
    except Conflict:
        return "conflict"


async def _await_blocked_by(
    sessionmaker: Any, holder_pid: int, *, watched: tuple[asyncio.Task[Any], ...] = ()
) -> int:
    """Return the backend pid blocked on a row lock held by ``holder_pid``.

    Polls a condition on pg_stat_activity. The poll stops early and fails with the
    task's own outcome if a watched operation finishes first, so a mis-ordered run
    reports what happened instead of waiting out the safety bound.
    """
    deadline = asyncio.get_running_loop().time() + _SAFETY_BOUND_SECONDS
    found: int | None = None
    async with UnitOfWork(sessionmaker) as uow:
        while found is None:
            # Postgres caches pg_stat_activity for the whole transaction; without
            # this, a waiter that blocks after the first poll is never observed.
            await uow.session.execute(text("SELECT pg_stat_clear_snapshot()"))
            waiter = await uow.session.scalar(
                text(
                    "SELECT pid FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND :holder = ANY(pg_blocking_pids(pid)) ORDER BY pid LIMIT 1"
                ),
                {"holder": holder_pid},
            )
            if waiter is not None:
                found = int(waiter)
                break
            for task in watched:
                if task.done():
                    outcome = "cancelled" if task.cancelled() else repr(_task_result(task))
                    snapshot = await _activity_snapshot(uow.session)
                    raise AssertionError(
                        f"a transaction finished before blocking on holder {holder_pid}: "
                        f"{outcome}; sessions: {snapshot}; "
                        f"watched task stacks: {[_task_stack(t) for t in watched]}"
                    )
            if asyncio.get_running_loop().time() > deadline:
                snapshot = await _activity_snapshot(uow.session)
                stacks = [_task_stack(task) for task in watched]
                raise AssertionError(
                    f"no backend blocked on holder pid {holder_pid}; sessions: {snapshot}; "
                    f"watched task stacks: {stacks}"
                )
            await asyncio.sleep(0.02)
    assert found is not None
    return found


async def _activity_snapshot(session: Any) -> list[dict[str, Any]]:
    """Diagnostic only: test-database sessions, waits and blockers (no data values)."""
    await session.execute(text("SELECT pg_stat_clear_snapshot()"))
    rows = await session.execute(
        text(
            "SELECT pid, state, wait_event_type, wait_event, "
            "pg_blocking_pids(pid) AS blocked_by, left(query, 60) AS query "
            "FROM pg_stat_activity WHERE datname = current_database() "
            "AND backend_type = 'client backend'"
        )
    )
    return [dict(row._mapping) for row in rows]


def _task_stack(task: asyncio.Task[Any]) -> list[str]:
    """Diagnostic only: the full await chain of a suspended task (function:line)."""
    chain: list[str] = []
    awaited: Any = task.get_coro()
    while awaited is not None and len(chain) < 30:
        frame = getattr(awaited, "cr_frame", None) or getattr(awaited, "gi_frame", None)
        if frame is None:
            chain.append(f"<{type(awaited).__name__}>")
            break
        chain.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
        awaited = getattr(awaited, "cr_await", None) or getattr(awaited, "gi_yieldfrom", None)
    return chain


def _task_result(task: asyncio.Task[Any]) -> object:
    """A finished task's exception if it raised, otherwise its result."""
    error = task.exception()
    return error if error is not None else task.result()


async def _run_ordering(
    sessionmaker: Any, holder: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Drive one forced commit order with real row locks and return the session ids.

    Stops after both transactions have committed; settlement assertions stay in the
    caller so each consumer states its own expectations.
    """
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60)

    async def do_clock_out(session: Any) -> None:
        await hourly_lifecycle.clock_out(
            session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )

    async def do_cancel(session: Any) -> None:
        await pay_cancellation.cancel_with_settlement(
            session,
            job_id=job_id,
            actor=employer,
            worker_cancel=False,
            reason="employer cancels at the same instant",
            now=out_at,
            settings=_settings(),
        )

    if holder == "clock_out_first":
        first, second = do_clock_out, do_cancel
    else:
        first, second = do_cancel, do_clock_out
    entered, release = asyncio.Event(), asyncio.Event()
    pid: dict[str, int] = {}
    holder_task = asyncio.create_task(_run_held(sessionmaker, first, entered, release, pid))
    waiter_task: asyncio.Task[str] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=_SAFETY_BOUND_SECONDS)
        assert pid["pid"] > 0
        waiter_task = asyncio.create_task(_run_plain(sessionmaker, second))
        waiter_pid = await _await_blocked_by(
            sessionmaker, pid["pid"], watched=(waiter_task, holder_task)
        )
        assert waiter_pid != pid["pid"]
        assert not waiter_task.done(), "the second transaction must wait on the first's locks"
        release.set()
        assert await holder_task == "committed"
        assert await waiter_task == "committed"
    finally:
        # Failure-path cleanup: every open transaction must end before the test returns,
        # otherwise the fixture TRUNCATE waits forever on the leaked row locks.
        release.set()
        pending = [t for t in (holder_task, waiter_task) if t is not None and not t.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(
            holder_task, *([waiter_task] if waiter_task else []), return_exceptions=True
        )
    return employer, worker, job_id, session_id


@pytest.mark.parametrize("holder", ["clock_out_first", "cancel_first"])
async def test_clock_out_and_cancellation_orderings_hold_the_earned_wage(
    sessionmaker: Any, holder: str
) -> None:
    """Both commit orders, forced with real row locks, keep the earned wage intact.

    ``clock_out_first``: clock-out holds the locks; cancellation is observed blocked on
    the clock-out backend, then runs after the commit and settles the 60 recorded
    minutes immediately.

    ``cancel_first``: cancellation holds the locks while the session is CLOCKED_IN
    (D-16-J hold); clock-out is observed blocked on the cancellation backend, then
    records the 60 minutes. Settlement waits for approval and pays the held obligation.
    """
    _employer, _worker, job_id, session_id = await _run_ordering(sessionmaker, holder)
    out_at = START + dt.timedelta(minutes=60)
    row = await _session(sessionmaker, session_id)
    assert row.clock_in_at is not None
    # Settled in-line (clock_out_first) or after approval (cancel_first); never PAID here.
    assert row.status in {"CLOCKED_OUT", "AUTO_APPROVED"}
    assert row.clock_out_at is not None and row.worked_minutes == 60
    if holder == "clock_out_first":
        ops = await _tranche_ops(sessionmaker, session_id)
        released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
        refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
        assert released == 10_000 and refunded == 30_000
        assert len({op.id for op in ops}) == len(ops)
        assert len({op.operation_key for op in ops}) == len(ops)
    else:
        await _assert_held_for_settlement(sessionmaker, session_id)
        await _settle_at_deadline(sessionmaker, session_id, out_at)
        ops = await _tranche_ops(sessionmaker, session_id)
        released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
        refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
        assert released == 10_000 and refunded == 30_000
        assert len({op.operation_key for op in ops}) == len(ops)
    assert released + refunded == 40_000  # principal conserved in both orderings
    # Honour: no completed-work or penalty event is written for an unpaid settlement.
    async with UnitOfWork(sessionmaker) as uow:
        honour = (
            (await uow.session.execute(select(HonourEvent).where(HonourEvent.job_id == job_id)))
            .scalars()
            .all()
        )
    assert [(e.event_type, e.delta) for e in honour] == [], [
        (e.event_type, e.delta) for e in honour
    ]


async def test_concurrent_manual_approve_and_auto_approve_release_once(
    sessionmaker: Any,
) -> None:
    """Approval races the AUTO_APPROVE timer: exactly one settles, once."""
    employer, worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=90)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=out_at,
            settings=_settings(),
        )
    deadline = out_at + dt.timedelta(hours=24)

    async def manual() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await hourly_lifecycle.approve(
                    uow.session,
                    session_id=session_id,
                    actor_id=employer,
                    actor_type="employer",
                    now=deadline,
                    settings=_settings(),
                )
            return "manual"
        except Conflict:
            return "conflict"

    async def auto() -> str:
        result = await _run_work_handler(
            sessionmaker, _Clock(deadline), work_handlers.auto_approve, session_id
        )
        payload = result.result or {}
        if payload.get("status") in {"AUTO_APPROVED", "APPROVED"}:
            return "auto"
        return "noop"

    outcomes = await asyncio.gather(manual(), auto())
    assert outcomes.count("manual") + outcomes.count("auto") == 1, outcomes

    row = await _session(sessionmaker, session_id)
    assert row.status in {"APPROVED", "AUTO_APPROVED"}
    assert row.final_amount_paise == 15_000
    ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
    refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
    assert released == 15_000
    assert released + refunded == 40_000  # principal conserved, nothing doubled
    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(HonourEvent.event_type == "completed_work")
                )
            )
            .scalars()
            .all()
        )
    assert events == []  # nothing is PAID yet, so no paid-work reward exists


async def test_concurrent_clock_out_and_cancellation_preserve_the_earned_wage(
    sessionmaker: Any,
) -> None:
    """Free race: whichever transaction commits first, the earned wage is preserved.

    This test lets the event loop choose the ordering and accepts either valid
    outcome. The two orderings are also proven deterministically in
    ``test_clock_out_and_cancellation_orderings_hold_the_earned_wage``.
    """
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60)

    async def clock_out() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await hourly_lifecycle.clock_out(
                    uow.session,
                    session_id=session_id,
                    actor_id=worker,
                    now=out_at,
                    settings=_settings(),
                )
            return "clocked_out"
        except Conflict:
            return "conflict"

    async def cancel() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await pay_cancellation.cancel_with_settlement(
                    uow.session,
                    job_id=job_id,
                    actor=employer,
                    worker_cancel=False,
                    reason="employer cancels at the same instant",
                    now=out_at,
                    settings=_settings(),
                )
            return "cancelled"
        except Conflict:
            return "conflict"

    outcomes: list[str] = list(await asyncio.gather(clock_out(), cancel()))
    row = await _session(sessionmaker, session_id)
    # Attendance evidence is never erased and the end time is never invented.
    assert row.clock_in_at is not None
    ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
    refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
    if row.status == "CLOCKED_IN":
        # Cancellation won while work was in progress (D-16-J): the principal is held
        # intact for the earned wage, so nothing has moved yet.
        assert outcomes == ["conflict", "cancelled"], outcomes
        assert ops == []
    elif ops:
        # Clock-out committed first: cancellation settled the recorded attendance.
        assert outcomes == ["clocked_out", "cancelled"], outcomes
        assert row.status in {"CLOCKED_OUT", "APPROVED", "AUTO_APPROVED", "PAID"}
        assert row.clock_out_at is not None and row.worked_minutes == 60
        assert released == 10_000
        assert released + refunded == 40_000
    else:
        # Cancellation committed while CLOCKED_IN (hold recorded); the later clock-out
        # succeeded. Settlement is deferred to approval, never lost (D-16-J/D-16-O).
        assert outcomes == ["clocked_out", "cancelled"], outcomes
        assert row.status == "CLOCKED_OUT" and row.worked_minutes == 60
        await _assert_held_for_settlement(sessionmaker, session_id)
        await _settle_at_deadline(sessionmaker, session_id, out_at)
        ops = await _tranche_ops(sessionmaker, session_id)
        released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
        refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
        assert released == 10_000
        assert released + refunded == 40_000


async def test_concurrent_settlement_confirmation_counts_the_receipt_once(
    sessionmaker: Any,
) -> None:
    """Two simultaneous counterparty confirmations settle the record once."""
    employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=90)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=out_at,
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        declaration = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=15_000, method="CASH", masked_reference="**cash"
            ),
            now=START + dt.timedelta(hours=2),
        )
    declaration_id = uuid.UUID(str(declaration["id"]))

    async def confirm() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await pay_service.respond_external_payment(
                    uow.session,
                    actor_id=worker,
                    declaration_id=declaration_id,
                    decision="confirm",
                    now=START + dt.timedelta(hours=3),
                    settings=_settings(),
                )
            return "confirmed"
        except Conflict:
            return "conflict"

    outcomes = await asyncio.gather(confirm(), confirm())
    assert outcomes.count("confirmed") == 1, outcomes
    async with UnitOfWork(sessionmaker) as uow:
        record = await uow.session.scalar(
            select(ExternalPaymentRecord).where(ExternalPaymentRecord.session_id == session_id)
        )
    assert record is not None
    assert record.confirmed_total_paise == 15_000
    assert record.balance_paise == 0 and record.state == "SETTLED"
    row = await _session(sessionmaker, session_id)
    assert row.status == "PAID" and row.payment_state == "SETTLED"
    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(HonourEvent.event_type == "completed_work")
                )
            )
            .scalars()
            .all()
        )
    assert len(events) == 2  # one per party, never duplicated by the loser
    assert {row.user_id for row in events} == {worker, employer}
    # No escrow artefact exists in a RECORD_ONLY settlement.
    escrow_ops = await _rows(
        sessionmaker, select(PaymentOperation).where(PaymentOperation.id.is_not(None))
    )
    assert escrow_ops == []


async def _trusted_arrival(sessionmaker: Any, session_id: uuid.UUID, *, at: dt.datetime) -> None:
    """Worker clock-in plus the employer's confirmation: a trusted arrival."""
    from app.db.models.jobs import BookingAssignment, Job

    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, row.assignment_id)
        job = await uow.session.raw.get_one(Job, assignment.job_id)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=assignment.worker_id, now=at
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session_id,
            actor_id=job.employer_id,
            actor_type="employer",
            now=at + dt.timedelta(seconds=30),
        )


async def _concurrent_cancel(
    sessionmaker: Any,
    *,
    job_id: uuid.UUID,
    actor: uuid.UUID,
    worker_cancel: bool,
    now: dt.datetime,
) -> tuple[bool, Any]:
    try:
        async with UnitOfWork(sessionmaker) as uow:
            result = await pay_cancellation.cancel_with_settlement(
                uow.session,
                job_id=job_id,
                actor=actor,
                worker_cancel=worker_cancel,
                reason="concurrent cancellation",
                now=now,
                settings=_settings(),
            )
        return True, result
    except Conflict:
        return False, None


async def test_concurrent_employer_cancellations_compensate_once(sessionmaker: Any) -> None:
    """Two employers cancelling the same session settle one guarantee, once."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=_worker,
            now=out_at,
            settings=_settings(),
        )

    cancel_at = out_at + dt.timedelta(minutes=1)
    outcomes = await asyncio.gather(
        _concurrent_cancel(
            sessionmaker, job_id=job_id, actor=employer, worker_cancel=False, now=cancel_at
        ),
        _concurrent_cancel(
            sessionmaker, job_id=job_id, actor=employer, worker_cancel=False, now=cancel_at
        ),
    )
    wins = [ok for ok, _ in outcomes]
    assert wins.count(True) == 1, outcomes
    ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
    refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
    # max(earned 10 000, arrival guarantee 20 000): one guarantee, never two.
    assert released == 20_000
    assert refunded == 20_000
    assert released + refunded == 40_000
    lengths = {
        len([op for op in ops if op.kind == "RELEASE"]),
        len([op for op in ops if op.kind == "REFUND"]),
    }
    assert 1 in lengths  # the refund is a single operation
    assert max(lengths) <= 2  # at most earned+yielded, never duplicated


async def test_concurrent_worker_and_employer_cancellation_keep_one_outcome(
    sessionmaker: Any,
) -> None:
    """A worker and an employer cancelling at once produce one coherent ledger."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    cancel_at = START - dt.timedelta(hours=1)
    outcomes = await asyncio.gather(
        _concurrent_cancel(
            sessionmaker, job_id=job_id, actor=employer, worker_cancel=False, now=cancel_at
        ),
        _concurrent_cancel(
            sessionmaker, job_id=job_id, actor=worker, worker_cancel=True, now=cancel_at
        ),
    )
    assert [ok for ok, _ in outcomes].count(True) == 1, outcomes
    ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
    refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
    assert released + refunded == 40_000
    if released == 10_000:  # the employer won: 25 % late-cancel guarantee
        assert refunded == 30_000
        worker_rows = await _rows(
            sessionmaker,
            select(HonourEvent).where(
                HonourEvent.user_id == worker, HonourEvent.event_type == "worker_cancel"
            ),
        )
        assert worker_rows == []
    else:  # the worker won: the principal is refunded, no guarantee is paid
        assert released == 0
        assert refunded == 40_000


async def test_concurrent_approval_and_cancellation_settle_the_same_money_once(
    sessionmaker: Any,
) -> None:
    """Approval and cancellation racing after clock-out never double-pay."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )

    race_at = out_at + dt.timedelta(minutes=5)

    async def approve() -> bool:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await hourly_lifecycle.approve(
                    uow.session,
                    session_id=session_id,
                    actor_id=employer,
                    actor_type="employer",
                    now=race_at,
                    settings=_settings(),
                )
            return True
        except Conflict:
            return False

    results = await asyncio.gather(
        approve(),
        _concurrent_cancel(
            sessionmaker, job_id=job_id, actor=employer, worker_cancel=False, now=race_at
        ),
    )
    assert results[0] or results[1][0]  # at least one path settled
    ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(op.requested_amount_paise for op in ops if op.kind == "RELEASE")
    refunded = sum(op.requested_amount_paise for op in ops if op.kind == "REFUND")
    assert released + refunded == 40_000  # never more than the captured principal
    assert released in {10_000, 20_000}  # earned alone, or earned + guarantee
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
    assert row.status in {"APPROVED", "AUTO_APPROVED", "PAID", "CLOCKED_OUT"}
