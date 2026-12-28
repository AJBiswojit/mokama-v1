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
    EscrowTranche,
    ExternalPaymentRecord,
    PaymentCapture,
    PaymentOperation,
)
from app.db.models.trust_ops import HonourEvent
from app.db.models.work import HourlySession
from app.modules.payments import cancellation as pay_cancellation
from app.modules.payments import service as pay_service
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.work import handlers as work_handlers
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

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
    """A clock-out at the cancellation instant can never lose the earned wage."""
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
        # The cancellation won while work was in progress (§4): the principal is
        # held intact for the earned wage, so nothing has moved yet.
        assert outcomes == ["conflict", "cancelled"], outcomes
        assert ops == []
    else:
        # The clock-out committed first, so the cancellation settled the recorded
        # attendance: the earned 60 minutes pay and only the remainder refunds.
        assert row.status in {"CLOCKED_OUT", "APPROVED", "AUTO_APPROVED", "PAID"}
        assert row.clock_out_at is not None and row.worked_minutes == 60
        assert released == 10_000
        assert refunded == 30_000
        assert released + refunded == 40_000
    async with UnitOfWork(sessionmaker) as uow:
        captures = list(
            (
                await uow.session.execute(
                    select(PaymentCapture).where(PaymentCapture.assignment_id == row.assignment_id)
                )
            )
            .scalars()
            .all()
        )
        tranches = list(
            (
                await uow.session.execute(
                    select(EscrowTranche).where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
    assert sum(c.actual_paise for c in captures) == 40_000
    assert sum(t.amount_paise for t in tranches) == 40_000

    # The earned minutes still settle from the held principal afterwards.
    if row.status == "CLOCKED_OUT":
        async with UnitOfWork(sessionmaker) as uow:
            view = await hourly_lifecycle.approve(
                uow.session,
                session_id=session_id,
                actor_id=employer,
                actor_type="employer",
                now=out_at + dt.timedelta(minutes=10),
                settings=_settings(),
            )
        assert view["final_amount_paise"] == 10_000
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
