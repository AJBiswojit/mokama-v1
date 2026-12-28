"""Prompt 16 §4: focused coverage for the hourly timer handlers and fencing.

These tests exercise the parts of ``app/modules/work/handlers.py`` that the
lifecycle suites reach only indirectly: the hourly no-show reminder and
declaration branches, the hourly approval reminder, hourly wage-proposal expiry,
and the stale-claim fence that must abort before any mutation. They assert
observable effects (notifications, honour rows, session state) rather than
implementation details.
"""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.core.uow import UnitOfWork
from app.db.models.trust_ops import OutboxEvent, ScheduledAction
from app.db.models.work import HourlySession, HourlySessionEvent, WageProposal
from app.modules.honour.events import no_show_cutoff, no_show_policy_seconds, no_show_reminder_at
from app.modules.scheduler import repository as scheduler_repository
from app.modules.scheduler.contracts import (
    Claim,
    HandlerContext,
    HandlerResult,
    StaleClaimError,
)
from app.modules.scheduler.handlers import production_registry
from app.modules.work import handlers as work_handlers
from sqlalchemy import select

from tests.integration.test_work_hourly_execution import (
    START,
    _rows,
    _seed_hourly,
    _session_row,
    _settings,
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


async def _run(
    sessionmaker: Any, now: dt.datetime, fn: Any, entity_id: uuid.UUID, action_type: str
) -> Any:
    async def _fence() -> bool:
        return True

    async with UnitOfWork(sessionmaker) as uow:
        ctx = SimpleNamespace(
            session=uow.session,
            clock=_Clock(now),
            settings=_settings(),
            claim=SimpleNamespace(action_type=action_type, entity_id=entity_id, payload={}),
            fence=_fence,
            done=lambda **result: HandlerResult(result=result),
            noop=lambda note: HandlerResult(result={"noop": note}, noop=True),
        )
        return await fn(ctx)


async def _notifications(sessionmaker: Any, entity_id: uuid.UUID) -> list[str]:
    rows = await _rows(
        sessionmaker,
        select(OutboxEvent).where(OutboxEvent.aggregate_id == str(entity_id)),
    )
    return sorted(row.event_type for row in rows)


async def _terms(sessionmaker: Any, session_id: uuid.UUID) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        from app.db.models.jobs import BookingAssignment

        assignment = await uow.session.raw.get_one(BookingAssignment, row.assignment_id)
    return dict(assignment.terms_snapshot or {})


async def test_hourly_no_show_reminder_and_system_declaration(sessionmaker: Any) -> None:
    """The hourly no-show branch reminds both parties, then declares once."""
    _employer, _worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    terms = await _terms(sessionmaker, session_id)
    declare_seconds, reminder_seconds = no_show_policy_seconds(terms)
    cutoff = no_show_cutoff(
        START,
        START + dt.timedelta(hours=4),
        declare_seconds,  # scheduled_end_at fallback
    )
    remind_at = no_show_reminder_at(START, cutoff, reminder_seconds)

    # Too early: nothing fires.
    early = await _run(
        sessionmaker,
        remind_at - dt.timedelta(minutes=1),
        work_handlers.no_show_reminder,
        session_id,
        "NO_SHOW_REMINDER",
    )
    assert early.noop and early.result == {"noop": "deadline_not_reached"}

    fired = await _run(
        sessionmaker, remind_at, work_handlers.no_show_reminder, session_id, "NO_SHOW_REMINDER"
    )
    assert fired.noop is False and fired.result == {"reminded": True}
    assert (await _notifications(sessionmaker, session_id)).count("work.no_show_reminder") == 2

    # Before the cutoff the declaration window is still closed.
    early_declare = await _run(
        sessionmaker,
        cutoff - dt.timedelta(minutes=1),
        work_handlers.no_show_declare,
        session_id,
        "NO_SHOW_DECLARE",
    )
    assert early_declare.noop and early_declare.result == {"noop": "deadline_not_reached"}

    declared = await _run(
        sessionmaker, cutoff, work_handlers.no_show_declare, session_id, "NO_SHOW_DECLARE"
    )
    assert declared.noop is False
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "NO_SHOW"

    # Replay after the fact is a no-op, never a second fault.
    again = await _run(
        sessionmaker,
        cutoff + dt.timedelta(minutes=5),
        work_handlers.no_show_declare,
        session_id,
        "NO_SHOW_DECLARE",
    )
    assert again.noop and again.result == {"noop": "state_moved_on"}


async def test_hourly_no_show_reminder_stands_down_after_clock_in(sessionmaker: Any) -> None:
    """A clocked-in session can never be declared absent."""
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    from app.modules.work import hourly_lifecycle

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    terms = await _terms(sessionmaker, session_id)
    declare_seconds, _reminder_seconds = no_show_policy_seconds(terms)
    cutoff = no_show_cutoff(START, START + dt.timedelta(hours=4), declare_seconds)
    result = await _run(
        sessionmaker,
        cutoff + dt.timedelta(minutes=5),
        work_handlers.no_show_declare,
        session_id,
        "NO_SHOW_DECLARE",
    )
    assert result.noop and result.result == {"noop": "arrival_recorded"}
    assert (await _session_row(sessionmaker, session_id)).status == "CLOCKED_IN"


async def test_hourly_approval_reminder_and_hourly_proposal_expiry(
    sessionmaker: Any,
) -> None:
    """The hourly branches of the approval reminder and proposal expiry fire."""
    employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    from app.modules.work import hourly_lifecycle

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )
    proposal = await _rows(
        sessionmaker,
        select(WageProposal).where(WageProposal.session_id == session_id),
    )

    reminder = await _run(
        sessionmaker,
        out_at + dt.timedelta(hours=12),
        work_handlers.approval_reminder,
        session_id,
        "APPROVAL_REMINDER_12H",
    )
    assert reminder.noop is False
    assert "work.approval_reminder" in await _notifications(sessionmaker, session_id)
    assert proposal == []  # no proposal is fabricated by a reminder

    # A pending hourly reduction expires on its TTL without settling money.
    async with UnitOfWork(sessionmaker) as uow:
        created = await hourly_lifecycle.propose_wage_adjustment(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            kind="reduce",
            proposed_minutes=48,
            amount_paise=2_000,  # 60 min paid 10 000 → 48 min paid 8 000
            reason="Proposed 48 minutes for the hour",
            now=out_at + dt.timedelta(minutes=1),
            settings=_settings(),
        )
    proposal_id = uuid.UUID(str(created["id"]))
    expired = await _run(
        sessionmaker,
        out_at + dt.timedelta(seconds=86_500),  # past the 24h TTL
        work_handlers.wage_proposal_expire,
        proposal_id,
        "WAGE_PROPOSAL_EXPIRE",
    )
    assert expired.noop is False
    async with UnitOfWork(sessionmaker) as uow:
        expired_row = await uow.session.raw.get_one(WageProposal, proposal_id)
    assert expired_row.status == "EXPIRED"
    assert (await _session_row(sessionmaker, session_id)).status == "CLOCKED_OUT"


async def test_stale_claim_is_fenced_before_any_hourly_mutation(sessionmaker: Any) -> None:
    """A lost lease aborts the handler with no state change and no notification."""
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    from app.modules.work import hourly_lifecycle

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )

    clock = _Clock(out_at + dt.timedelta(seconds=86_401))
    async with UnitOfWork(sessionmaker) as uow:
        due = await scheduler_repository.claim_due(
            uow.session, now=clock.now(), limit=50, max_attempts=5, lease_seconds=60
        )
    target = next(row for row in due if row.action_type == "AUTO_APPROVE")
    claim = Claim(
        action_id=target.id,
        action_type=target.action_type,
        entity_type=target.entity_type,
        entity_id=target.entity_id,
        logical_key=target.logical_key,
        payload=dict(target.payload or {}),
        lease_token=target.lease_token,
        fencing_token=target.fencing_token,
        attempts=target.attempts,
        original_run_at=target.original_run_at,
    )
    async with UnitOfWork(sessionmaker) as uow:
        # Supersede the running row after the claim: the fence must reject it.
        row = await uow.session.raw.get_one(ScheduledAction, target.id)
        row.status = "cancelled"
        row.cancelled_at = clock.now()
    before = await _session_row(sessionmaker, session_id)
    notifications = await _notifications(sessionmaker, session_id)

    handler = production_registry().get("AUTO_APPROVE")
    assert handler is not None
    with pytest.raises(StaleClaimError):
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session, claim=claim, clock=cast("Any", clock), settings=_settings()
            )
            await handler.run(ctx)  # type: ignore[arg-type]
            raise AssertionError("unreachable")  # pragma: no cover
    after = await _session_row(sessionmaker, session_id)
    assert after.status == before.status
    assert after.approved_minutes == before.approved_minutes
    assert after.final_amount_paise == before.final_amount_paise
    assert await _notifications(sessionmaker, session_id) == notifications
    assert await _tranche_operations(sessionmaker, session_id) == []


async def _tranche_operations(sessionmaker: Any, session_id: uuid.UUID) -> list[Any]:
    from app.db.models.payments import EscrowTranche, PaymentOperation

    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(PaymentOperation)
                    .join(EscrowTranche, EscrowTranche.id == PaymentOperation.tranche_id)
                    .where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def test_hourly_clock_out_timers_guard_their_deadlines(sessionmaker: Any) -> None:
    """Both clock-out timers no-op before their deadline and after clock-out."""
    _employer, worker, _job_id, session_id = await _seed_hourly(sessionmaker)
    from app.modules.work import hourly_lifecycle

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    end_at = START + dt.timedelta(hours=4)

    too_early = await _run(
        sessionmaker,
        end_at - dt.timedelta(minutes=1),
        work_handlers.hourly_clock_out_reminder,
        session_id,
        "HOURLY_CLOCK_OUT_REMINDER",
    )
    assert too_early.noop and too_early.result == {"noop": "deadline_not_reached"}
    overdue_early = await _run(
        sessionmaker,
        end_at + dt.timedelta(hours=23),
        work_handlers.hourly_clock_out_overdue,
        session_id,
        "HOURLY_CLOCK_OUT_OVERDUE",
    )
    assert overdue_early.noop and overdue_early.result == {"noop": "deadline_not_reached"}

    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=end_at, settings=_settings()
        )
    moved_on = await _run(
        sessionmaker,
        end_at + dt.timedelta(hours=24),
        work_handlers.hourly_clock_out_overdue,
        session_id,
        "HOURLY_CLOCK_OUT_OVERDUE",
    )
    assert moved_on.noop and moved_on.result == {"noop": "state_moved_on"}
    assert await _tranche_operations(sessionmaker, session_id) == []  # no money moved


async def test_hourly_no_show_decision_expiry_resolves_once_without_repaying(
    sessionmaker: Any,
) -> None:
    """The 24h employer decision window closes a declared hourly no-show once.

    This is the losing branch of "clock-in versus no-show declaration": the
    declaration already refunded the principal, so the resolution may only record
    the fact — never a second refund, never a replacement shift, and never an
    invented attendance.
    """
    _employer, _worker, _job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    terms = await _terms(sessionmaker, session_id)
    declare_seconds, _reminder_seconds = no_show_policy_seconds(terms)
    cutoff = no_show_cutoff(START, START + dt.timedelta(hours=4), declare_seconds)
    declared = await _run(
        sessionmaker, cutoff, work_handlers.no_show_declare, session_id, "NO_SHOW_DECLARE"
    )
    assert declared.noop is False
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "NO_SHOW" and row.no_show_declared_at is not None
    declared_at = row.no_show_declared_at
    refunds = [
        op for op in await _tranche_operations(sessionmaker, session_id) if op.kind == "REFUND"
    ]
    assert [op.requested_amount_paise for op in refunds] == [40_000]

    window = dt.timedelta(seconds=86_400)  # NO_SHOW_EMPLOYER_DECISION_SECONDS default
    early = await _run(
        sessionmaker,
        declared_at + window - dt.timedelta(minutes=1),
        work_handlers.no_show_decision_expire,
        session_id,
        "NO_SHOW_DECISION_EXPIRE",
    )
    assert early.noop and early.result == {"noop": "deadline_not_reached"}

    closed = await _run(
        sessionmaker,
        declared_at + window,
        work_handlers.no_show_decision_expire,
        session_id,
        "NO_SHOW_DECISION_EXPIRE",
    )
    assert closed.noop is False and closed.result == {"status": "NO_SHOW"}

    decisions = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.session_id == session_id,
            HourlySessionEvent.reason == "no_show_decision_expire",
        ),
    )
    assert len(decisions) == 1
    assert decisions[0].evidence["replacement_shift_created"] is False
    assert decisions[0].evidence["payment_mode"] == "ESCROW"
    assert (await _session_row(sessionmaker, session_id)).status == "NO_SHOW"

    # Replay: the resolution is a recorded fact, not a repeating side effect.
    replay = await _run(
        sessionmaker,
        declared_at + window + dt.timedelta(hours=1),
        work_handlers.no_show_decision_expire,
        session_id,
        "NO_SHOW_DECISION_EXPIRE",
    )
    assert replay.noop is False
    again = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.session_id == session_id,
            HourlySessionEvent.reason == "no_show_decision_expire",
        ),
    )
    assert len(again) == 1
    refunds = [
        op for op in await _tranche_operations(sessionmaker, session_id) if op.kind == "REFUND"
    ]
    assert [op.requested_amount_paise for op in refunds] == [40_000]  # never refunded twice
