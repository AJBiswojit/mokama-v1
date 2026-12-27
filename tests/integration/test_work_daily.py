"""Prompt 15 per-day work execution on real PostgreSQL (time-travel).

Service-level flows mirror the Prompt 14 escrow suite: bookings are funded
through the real mock-provider capture path, timers run through the Mode A
handlers with the frozen clock, and money settles only through signed
provider events — PAID is never asserted from an approval alone.
"""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute
from app.db.models.identity import EmployerProfile, WorkerProfile
from app.db.models.jobs import BookingAssignment, BookingReservation, Job
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentRecord,
    PaymentOperation,
)
from app.db.models.trust_ops import AuditLog, HonourEvent, OutboxEvent, ScheduledAction
from app.db.models.work import ArrivalCheck, WageProposal, WorkDay, WorkDayEvent
from app.modules.jobs.schemas import JobCreate
from app.modules.jobs.service import JobService
from app.modules.jobs.service import Principal as JobPrincipal
from app.modules.payments import handlers as pay_handlers
from app.modules.payments import service as pay_service
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.requests.service import Principal, RequestService
from app.modules.scheduler.contracts import HandlerResult
from app.modules.work import handlers as work_handlers
from app.modules.work import service as work_service
from sqlalchemy import select

from tests.integration.jobs_support import job_body
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_escrow_lifecycle import (
    SettingsStub,
    booking,
    capture,
    event,
    publish,
    ready,
    settings_for,
)

pytestmark = pytest.mark.integration

WAGE = 60000


async def _true() -> bool:
    return True


def _ctx(session: Any, clock: Any, action_type: str, entity_id: uuid.UUID, stub: Any = None) -> Any:
    return SimpleNamespace(
        session=session,
        clock=clock,
        settings=stub or SettingsStub(),
        claim=SimpleNamespace(action_type=action_type, entity_id=entity_id),
        fence=_true,
        done=lambda **result: HandlerResult(result=result),
        noop=lambda note: HandlerResult(result={"noop": note}, noop=True),
    )


async def _run_handler(
    sessions: Any,
    clock: Any,
    fn: Any,
    action_type: str,
    entity_id: uuid.UUID,
    stub: Any = None,
) -> HandlerResult:
    async with UnitOfWork(sessions) as uow:
        result = cast(
            HandlerResult, await fn(_ctx(uow.session, clock, action_type, entity_id, stub))
        )
    return result


async def _funded(
    sessions: Any,
    settings: Any,
    clock: Any,
    *,
    days: int = 1,
    plan: str = "full_upfront",
    wage: int = WAGE,
) -> dict[str, Any]:
    ids = await booking(sessions, clock, days=days, plan=plan, wage=wage)
    result = await ready(sessions, settings, clock, ids)
    for order in result["orders"]:
        await capture(sessions, settings, clock, ids, uuid.UUID(order["tranche_id"]), wage)
    return ids


async def _day(sessions: Any, day_id: uuid.UUID) -> WorkDay:
    async with UnitOfWork(sessions) as uow:
        day = cast(WorkDay, await uow.session.raw.get_one(WorkDay, day_id))
    return day


async def _job(sessions: Any, job_id: uuid.UUID) -> Job:
    async with UnitOfWork(sessions) as uow:
        job = cast(Job, await uow.session.raw.get_one(Job, job_id))
    return job


async def _assignment(sessions: Any, assignment_id: uuid.UUID) -> BookingAssignment:
    async with UnitOfWork(sessions) as uow:
        assignment = cast(
            BookingAssignment, await uow.session.raw.get_one(BookingAssignment, assignment_id)
        )
    return assignment


async def _settle_all(sessions: Any, settings: Any, clock: Any) -> None:
    """Drive every pending provider operation to confirmation via publish."""
    for _round in range(4):
        await publish(sessions, settings, clock)
        async with UnitOfWork(sessions) as uow:
            operations = (
                (
                    await uow.session.execute(
                        select(PaymentOperation)
                        .where(PaymentOperation.status.in_(("SUBMITTED", "UNKNOWN")))
                        .order_by(PaymentOperation.created_at, PaymentOperation.id)
                    )
                )
                .scalars()
                .all()
            )
            snapshot = [
                (
                    "release.settled" if op.kind == "RELEASE" else "refund.processed",
                    op.operation_key,
                    op.provider_reference,
                    op.requested_amount_paise,
                )
                for op in operations
                if op.provider_reference
            ]
        if not snapshot:
            return
        for kind, key, reference, amount in snapshot:
            await event(
                sessions,
                settings,
                clock,
                kind=kind,
                operation_key=key,
                provider_reference=reference,
                amount_paise=amount,
            )
            await publish(sessions, settings, clock)


async def _honour_rows(sessions: Any, user_id: uuid.UUID, event_type: str) -> list[Any]:
    async with UnitOfWork(sessions) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(HonourEvent)
                    .where(HonourEvent.user_id == user_id, HonourEvent.event_type == event_type)
                    .order_by(HonourEvent.sequence_no)
                )
            )
            .scalars()
            .all()
        )
    return rows


async def _score(sessions: Any, user_id: uuid.UUID, role: str) -> int:
    model = WorkerProfile if role == "worker" else EmployerProfile
    async with UnitOfWork(sessions) as uow:
        profile = await uow.session.scalar(select(model).where(model.user_id == user_id))
        assert profile is not None
        score = cast(int, profile.honour_score)
    return score


async def _action(sessions: Any, action_type: str, entity_id: uuid.UUID) -> Any:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(ScheduledAction)
                    .where(
                        ScheduledAction.action_type == action_type,
                        ScheduledAction.entity_id == entity_id,
                    )
                    .order_by(ScheduledAction.generation.desc())
                )
            )
            .scalars()
            .all()
        )
        return rows[0] if rows else None


async def _arrive_and_finish(
    sessions: Any,
    clock: Any,
    ids: dict[str, Any],
    day_id: uuid.UUID,
    *,
    confirm: bool = True,
    stub: Any = None,
) -> WorkDay:
    day = await _day(sessions, day_id)
    clock.set(day.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessions) as uow:
        await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=day_id,
            latitude=None,
            longitude=None,
            now=clock.now(),
            settings=stub,
        )
    if confirm:
        async with UnitOfWork(sessions) as uow:
            await work_service.confirm_arrival(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=day_id,
                now=clock.now(),
                settings=stub,
            )
    day = await _day(sessions, day_id)
    clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessions) as uow:
        await work_service.finish(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=day_id,
            now=clock.now(),
            settings=stub,
        )
    return await _day(sessions, day_id)


async def test_happy_path_arrival_autoconfirm_approve_and_paid_completes_once(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=2)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)

    # Arrival window opens 60 minutes before start; one minute earlier refuses.
    frozen_clock.set(day.scheduled_start_at - dt.timedelta(minutes=61))
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.arrive(
                uow.session,
                actor_id=ids["worker"],
                work_day_id=day_id,
                latitude=None,
                longitude=None,
                now=frozen_clock.now(),
            )

    frozen_clock.set(day.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=day_id,
            latitude=None,
            longitude=None,
            now=frozen_clock.now(),
        )
    assert view["status"] == "WORKER_ARRIVED"
    job = await _job(sessionmaker, ids["job"])
    assignment = await _assignment(sessionmaker, ids["assignment"])
    assert job.status == "IN_PROGRESS" and assignment.status == "in_progress"
    # Arrival cancels the no-show timers and arms auto-confirm.
    declare = await _action(sessionmaker, "NO_SHOW_DECLARE", day_id)
    assert declare is not None and declare.status == "cancelled"
    auto = await _action(sessionmaker, "ARRIVAL_AUTO_CONFIRM", day_id)
    assert auto is not None and auto.status == "pending"

    # Auto-confirm fires at +30m from the recorded arrival, not before.
    arrived_at = (await _day(sessionmaker, day_id)).worker_arrived_at
    assert arrived_at is not None
    frozen_clock.set(arrived_at + dt.timedelta(minutes=29))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.arrival_auto_confirm,
        "ARRIVAL_AUTO_CONFIRM",
        day_id,
    )
    assert result.noop
    frozen_clock.set(arrived_at + dt.timedelta(minutes=30))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.arrival_auto_confirm,
        "ARRIVAL_AUTO_CONFIRM",
        day_id,
    )
    assert result.result == {"status": "ARRIVAL_CONFIRMED"}
    day = await _day(sessionmaker, day_id)
    assert day.arrival_confirmed_by == "system"

    # Finish opens the review window; employer approves; money settles via
    # provider confirmation only.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.finish(
            uow.session, actor_id=ids["worker"], work_day_id=day_id, now=frozen_clock.now()
        )
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=0,
            now=frozen_clock.now(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "PENDING"
    auto_approve = await _action(sessionmaker, "AUTO_APPROVE", day_id)
    assert auto_approve is not None and auto_approve.status == "cancelled"

    await _settle_all(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID" and day.payment_state == "SETTLED"
    # Day 2 is untouched: job stays in progress until every unit is terminal.
    job = await _job(sessionmaker, ids["job"])
    assert job.status == "IN_PROGRESS"

    # Second day completes the job exactly once with Honour applied once.
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][1])
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=ids["days"][1],
            bonus_paise=0,
            now=frozen_clock.now(),
        )
    await _settle_all(sessionmaker, settings, frozen_clock)
    job = await _job(sessionmaker, ids["job"])
    assignment = await _assignment(sessionmaker, ids["assignment"])
    assert job.status == "COMPLETED" and assignment.status == "completed"
    assert (
        await _score(sessionmaker, ids["worker"], "worker") == 57
    )  # 50 + fast-accept +2 + completed +5
    assert await _score(sessionmaker, ids["employer"], "employer") == 53
    assert len(await _honour_rows(sessionmaker, ids["worker"], "completed_work")) == 1
    assert len(await _honour_rows(sessionmaker, ids["employer"], "employer_on_time")) == 1
    # Replaying settlement hooks cannot complete or reward twice.
    await _settle_all(sessionmaker, settings, frozen_clock)
    assert len(await _honour_rows(sessionmaker, ids["worker"], "completed_work")) == 1


async def test_no_show_reminder_declare_refund_honour_and_reopen_decision(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=2)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    cutoff = day.scheduled_start_at + dt.timedelta(hours=4)

    # Reminder at start+2h notifies both parties exactly once.
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(hours=2))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_reminder, "NO_SHOW_REMINDER", day_id
    )
    assert result.result == {"reminded": True}
    await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_reminder, "NO_SHOW_REMINDER", day_id
    )
    async with UnitOfWork(sessionmaker) as uow:
        reminders = (
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "work.no_show_reminder")
                )
            )
            .scalars()
            .all()
        )
    assert len(reminders) == 2

    # An early employer report before the cutoff is evidence only.
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.report_no_show(
            uow.session, actor_id=ids["employer"], work_day_id=day_id, now=frozen_clock.now()
        )
    assert (await _day(sessionmaker, day_id)).status == "SCHEDULED"

    # Declaration at the cutoff refunds the day and penalizes the worker.
    frozen_clock.set(cutoff)
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", day_id
    )
    assert result.result == {"status": "NO_SHOW"}
    day = await _day(sessionmaker, day_id)
    assert day.status == "NO_SHOW" and day.no_show_declared_at == cutoff
    assert (
        await _score(sessionmaker, ids["worker"], "worker") == 44
    )  # 52 after fast-accept, then -8
    assert len(await _honour_rows(sessionmaker, ids["worker"], "worker_no_show")) == 1
    decision_timer = await _action(sessionmaker, "NO_SHOW_DECISION_EXPIRE", day_id)
    assert decision_timer is not None and decision_timer.status == "pending"
    await _settle_all(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, day_id)
    assert day.payment_state == "SETTLED" and day.status == "NO_SHOW"

    # Employer decision: reopen remaining future dates under a new assignment.
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await work_service.no_show_decision(
            uow.session,
            actor_id=ids["employer"],
            job_id=ids["job"],
            decision="reopen",
            now=frozen_clock.now(),
        )
    assert outcome["decision"] == "reopen" and outcome["job_status"] == "OPEN"
    assert (await _day(sessionmaker, ids["days"][1])).status == "CANCELLED"
    reservation = await _assignment(sessionmaker, ids["assignment"])
    assert reservation.status == "cancelled"
    async with UnitOfWork(sessionmaker) as uow:
        active = (
            (
                await uow.session.execute(
                    select(BookingReservation).where(
                        BookingReservation.assignment_id == ids["assignment"],
                        BookingReservation.active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert active == []
    # A second decision has nothing pending.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.no_show_decision(
                uow.session,
                actor_id=ids["employer"],
                job_id=ids["job"],
                decision="cancel",
                now=frozen_clock.now(),
            )
    await _settle_all(sessionmaker, settings, frozen_clock)


async def test_no_show_decision_expire_auto_reopens_future_dates(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    # Three days: at the +24h decision expiry, day 2's start has passed but
    # day 3 is still future, so the future-only reopen applies.
    ids = await _funded(sessionmaker, settings, frozen_clock, days=3)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(hours=4))
    await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", day_id
    )
    assert (await _day(sessionmaker, day_id)).status == "NO_SHOW"
    await _settle_all(sessionmaker, settings, frozen_clock)

    # No employer decision within 24h: the expiry handler reopens (future-only).
    frozen_clock.advance(seconds=86400)
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.no_show_decision_expire,
        "NO_SHOW_DECISION_EXPIRE",
        day_id,
    )
    assert result.result == {"decision": "reopen"}
    job = await _job(sessionmaker, ids["job"])
    assert job.status == "OPEN"
    assert (await _day(sessionmaker, ids["days"][1])).status == "CANCELLED"
    assert (await _day(sessionmaker, ids["days"][2])).status == "CANCELLED"


async def test_auto_approve_silent_employer_honour_and_release(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day = await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])

    frozen_clock.set((day.work_finished_at or day.scheduled_end_at) + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.auto_approve, "AUTO_APPROVE", ids["days"][0]
    )
    assert result.result == {"status": "AUTO_APPROVED"}
    day = await _day(sessionmaker, ids["days"][0])
    assert day.approved_by == "system"
    assert await _score(sessionmaker, ids["employer"], "employer") == 49
    rows = await _honour_rows(sessionmaker, ids["employer"], "employer_silent_review")
    assert len(rows) == 1 and rows[0].effective_delta == -1

    await _settle_all(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, ids["days"][0])
    assert day.status == "PAID"
    job = await _job(sessionmaker, ids["job"])
    assert job.status == "COMPLETED"
    # Silent review forfeits the on-time reward.
    assert await _honour_rows(sessionmaker, ids["employer"], "employer_on_time") == []


async def test_wage_reduction_floor_guards_and_accepted_reduction_settles_reduced(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id = ids["days"][0]

    # Without an authoritative floor configured, reductions fail closed.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.create_proposal(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=day_id,
                kind="reduce",
                amount_paise=10000,
                reason="test",
                now=frozen_clock.now(),
                settings=SettingsStub(),
            )
    floored = SettingsStub(WAGE_FLOOR_PER_DAY_PAISE=30000)
    # Below the floor refuses at creation.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.create_proposal(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=day_id,
                kind="reduce",
                amount_paise=40000,
                reason="test",
                now=frozen_clock.now(),
                settings=floored,
            )
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.create_proposal(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            kind="reduce",
            amount_paise=20000,
            reason="rain stopped work",
            now=frozen_clock.now(),
            settings=floored,
        )
    proposal_id = uuid.UUID(view["id"])
    # One pending proposal per day is enforced before the worker answers.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.create_proposal(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=day_id,
                kind="bonus",
                amount_paise=1000,
                reason="test",
                now=frozen_clock.now(),
                settings=floored,
            )
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.respond_proposal(
            uow.session,
            actor_id=ids["worker"],
            proposal_id=proposal_id,
            decision="accept",
            now=frozen_clock.now(),
            settings=floored,
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.wage_adjustment_paise == -20000
    async with UnitOfWork(sessionmaker) as uow:
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation)
                    .where(PaymentOperation.tranche_id.is_not(None))
                    .order_by(PaymentOperation.requested_amount_paise)
                )
            )
            .scalars()
            .all()
        )
        amounts = sorted((op.kind, op.requested_amount_paise) for op in operations)
    assert ("RELEASE", 40000) in amounts and ("REFUND", 20000) in amounts
    await _settle_all(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID"
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"


async def test_wage_reduction_rejected_then_full_wage_at_deadline(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day = await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    floored = SettingsStub(WAGE_FLOOR_PER_DAY_PAISE=0)
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.create_proposal(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=ids["days"][0],
            kind="reduce",
            amount_paise=15000,
            reason="test",
            now=frozen_clock.now(),
            settings=floored,
        )
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.respond_proposal(
            uow.session,
            actor_id=ids["worker"],
            proposal_id=uuid.UUID(view["id"]),
            decision="reject",
            now=frozen_clock.now(),
            settings=floored,
        )
    day = await _day(sessionmaker, ids["days"][0])
    assert day.wage_adjustment_paise == 0

    frozen_clock.set((day.work_finished_at or day.scheduled_end_at) + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.auto_approve,
        "AUTO_APPROVE",
        ids["days"][0],
        floored,
    )
    assert result.result == {"status": "AUTO_APPROVED"}
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.kind == "RELEASE")
            )
        ).scalar_one()
        assert operation.requested_amount_paise == WAGE


async def test_wage_proposal_expires_and_full_wage_releases_at_original_deadline(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day = await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    stub = SettingsStub(WAGE_FLOOR_PER_DAY_PAISE=0, WAGE_PROPOSAL_TTL_SECONDS=3600)
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.create_proposal(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=ids["days"][0],
            kind="reduce",
            amount_paise=10000,
            reason="test",
            now=frozen_clock.now(),
            settings=stub,
        )
    proposal_id = uuid.UUID(view["id"])
    frozen_clock.advance(seconds=3601)
    # Responding after the deadline refuses even before the timer runs.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.respond_proposal(
                uow.session,
                actor_id=ids["worker"],
                proposal_id=proposal_id,
                decision="accept",
                now=frozen_clock.now(),
                settings=stub,
            )
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.wage_proposal_expire,
        "WAGE_PROPOSAL_EXPIRE",
        proposal_id,
        stub,
    )
    assert result.result == {"status": "EXPIRED"}
    async with UnitOfWork(sessionmaker) as uow:
        proposal = await uow.session.raw.get_one(WageProposal, proposal_id)
        assert proposal.status == "EXPIRED" and proposal.responded_at is not None

    # The proposal never extended the original 24h review deadline.
    frozen_clock.set((day.work_finished_at or day.scheduled_end_at) + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.auto_approve, "AUTO_APPROVE", ids["days"][0], stub
    )
    assert result.result == {"status": "AUTO_APPROVED"}
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.kind == "RELEASE")
            )
        ).scalar_one()
        assert operation.requested_amount_paise == WAGE


async def test_bonus_cap_and_topup_funded_after_approval_releases(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id = ids["days"][0]

    # Default cap is 100% of the day wage: 60001 exceeds it.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.approve(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=day_id,
                bonus_paise=WAGE + 1,
                now=frozen_clock.now(),
            )
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=10000,
            now=frozen_clock.now(),
        )
    assert view["status"] == "APPROVED" and view["due_paise"] == WAGE + 10000
    day = await _day(sessionmaker, day_id)
    assert day.wage_adjustment_paise == 10000
    async with UnitOfWork(sessionmaker) as uow:
        topup = (
            await uow.session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == ids["assignment"], EscrowTranche.kind == "topup"
                )
            )
        ).scalar_one()
        topup_id = topup.id
    assert topup.status == "PENDING_FUNDING" and topup.amount_paise == 10000

    # The base wage settles without waiting for the optional bonus.
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        base_op = (
            await uow.session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.kind == "RELEASE", PaymentOperation.tranche_id != topup_id
                )
            )
        ).scalar_one()
        base_snapshot = (
            base_op.operation_key,
            base_op.provider_reference,
            base_op.requested_amount_paise,
        )
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=base_snapshot[0],
        provider_reference=base_snapshot[1],
        amount_paise=base_snapshot[2],
    )
    await publish(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID"

    # Funding the top-up releases the bonus against the already-paid day.
    await capture(sessionmaker, settings, frozen_clock, ids, topup_id, 10000)
    await _settle_all(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        topup = await uow.session.raw.get_one(EscrowTranche, topup_id)
        assert topup.released_to_worker_paise == 10000
        assert topup.status == "RELEASED"
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"


async def _record_only_booking(sessions: Any, clock: Any, *, wage: int = WAGE) -> dict[str, Any]:
    from app.modules.reference.seed import run_seed

    clock.set(dt.datetime(2026, 12, 19, 6, tzinfo=dt.UTC))
    await run_seed(sessions)
    refs = await reference_data(sessions)
    now = clock.now()
    employer, employer_session = await make_employer(sessions, now=now, refs=refs)
    worker, worker_session = await make_worker(sessions, now=now, refs=refs)
    jobs = JobService(sessions, clock, SettingsStub())
    start = dt.date(2026, 12, 20)
    values = job_body(refs, start_date=start, end_date=start)
    values["wage_per_day_paise"] = wage
    async with UnitOfWork(sessions) as uow:
        created = await jobs.create(
            uow.session,
            principal=JobPrincipal(employer, employer_session),
            body=JobCreate.model_validate(values),
        )
        job_id = uuid.UUID(created["job"]["id"])
    requests = RequestService(
        sessions, clock, SettingsStub(), deployment_payment_mode="RECORD_ONLY", mock_allowed=False
    )
    async with UnitOfWork(sessions) as uow:
        offered = await requests.create_request(
            uow.session,
            principal=Principal(employer, employer_session),
            job_id=job_id,
            worker_user_id=worker,
        )
        request_id = uuid.UUID(offered["request"]["id"])
    async with UnitOfWork(sessions) as uow:
        await requests.accept(
            uow.session, principal=Principal(worker, worker_session), request_id=request_id
        )
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job_id)
            )
        ).scalar_one()
        rows = (
            (
                await uow.session.execute(
                    select(WorkDay)
                    .where(WorkDay.assignment_id == assignment.id)
                    .order_by(WorkDay.work_date)
                )
            )
            .scalars()
            .all()
        )
        assert assignment.status == "booked" and assignment.payment_mode == "RECORD_ONLY"
    return {
        "job": job_id,
        "assignment": assignment.id,
        "request": request_id,
        "employer": employer,
        "worker": worker,
        "employer_session": employer_session,
        "worker_session": worker_session,
        "days": [row.id for row in rows],
    }


async def test_record_only_partial_then_full_external_confirmation_pays(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _record_only_booking(sessionmaker, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)

    async with UnitOfWork(sessionmaker) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=0,
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "DUE"
    async with UnitOfWork(sessionmaker) as uow:
        record = (
            await uow.session.execute(
                select(ExternalPaymentRecord).where(ExternalPaymentRecord.work_day_id == day_id)
            )
        ).scalar_one()
        assert record.state == "OUTSTANDING" and record.agreed_due_paise == WAGE
        record_id = record.id
    reminder = await _action(sessionmaker, "EXTERNAL_PAYMENT_REMINDER", record_id)
    assert reminder is not None and reminder.status == "pending"

    async def declare(amount: int) -> uuid.UUID:
        async with UnitOfWork(sessionmaker) as uow:
            view = await pay_service.declare_external_payment(
                uow.session,
                actor_id=ids["employer"],
                unit_id=day_id,
                unit_type="work_day",
                body=ExternalDeclarationCreate(
                    amount_paise=amount, method="CASH", masked_reference="**cash"
                ),
                now=frozen_clock.now(),
            )
        return uuid.UUID(str(view["id"]))

    async def confirm(declaration_id: uuid.UUID) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await pay_service.respond_external_payment(
                uow.session,
                actor_id=ids["worker"],
                declaration_id=declaration_id,
                decision="confirm",
                now=frozen_clock.now(),
                settings=SettingsStub(),
            )

    await confirm(await declare(25000))
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "PARTIALLY_PAID"
    await confirm(await declare(WAGE - 25000))
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID" and day.payment_state == "SETTLED"
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    assert await _score(sessionmaker, ids["worker"], "worker") == 57


async def test_rolling_unfunded_day_blocks_arrival_without_worker_penalty(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, days=2, plan="per_day_tranche")
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    first = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, first, WAGE)
    async with UnitOfWork(sessionmaker) as uow:
        second = (
            await uow.session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == ids["assignment"],
                    EscrowTranche.work_day_id == ids["days"][1],
                )
            )
        ).scalar_one()
        second_id = second.id
        cutoff = second.funding_deadline
    assert cutoff is not None
    frozen_clock.set(cutoff)
    result = await _run_handler(
        sessionmaker, frozen_clock, pay_handlers.rolling, "NEXT_DAY_FUNDING_EXPIRE", second_id
    )
    assert result.result == {"status": "UNFUNDED"}
    day2 = await _day(sessionmaker, ids["days"][1])
    assert day2.status == "UNFUNDED"

    frozen_clock.set(day2.scheduled_start_at - dt.timedelta(minutes=30))
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.arrive(
                uow.session,
                actor_id=ids["worker"],
                work_day_id=ids["days"][1],
                latitude=None,
                longitude=None,
                now=frozen_clock.now(),
            )
    assert await _honour_rows(sessionmaker, ids["worker"], "worker_no_show") == []
    assert await _score(sessionmaker, ids["worker"], "worker") == 52  # fast-accept only, no penalty


async def test_disputed_day_blocks_approve_and_auto_approve(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day = await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            Dispute(
                id=uuid.uuid4(),
                kind="FINANCIAL",
                scope_type="work_day",
                assignment_id=ids["assignment"],
                work_day_id=ids["days"][0],
                raised_by=ids["worker"],
                raised_by_role="worker",
                against_user_id=ids["employer"],
                category="wrong_amount",
                description="test dispute",
                status="OPEN",
            )
        )
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.approve(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=ids["days"][0],
                bonus_paise=0,
                now=frozen_clock.now(),
            )
    frozen_clock.set((day.work_finished_at or day.scheduled_end_at) + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.auto_approve, "AUTO_APPROVE", ids["days"][0]
    )
    assert result.noop and result.result == {"noop": "dispute_open"}
    assert (await _day(sessionmaker, ids["days"][0])).status == "WORK_FINISHED"


async def test_location_check_stores_only_distance_and_within_radius(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=2)
    async with UnitOfWork(sessionmaker) as uow:
        job = await uow.session.raw.get_one(Job, ids["job"])
        job.site_latitude = 20.0
        job.site_longitude = 85.0
    stub = SettingsStub(LOCATION_CHECK_ENABLED=True, LOCATION_CHECK_RADIUS_M=500)

    day1 = await _day(sessionmaker, ids["days"][0])
    frozen_clock.set(day1.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=ids["days"][0],
            latitude=20.0027,
            longitude=85.0,
            now=frozen_clock.now(),
            settings=stub,
        )
    day2 = await _day(sessionmaker, ids["days"][1])
    frozen_clock.set(day2.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=ids["days"][1],
            latitude=20.01,
            longitude=85.0,
            now=frozen_clock.now(),
            settings=stub,
        )
    async with UnitOfWork(sessionmaker) as uow:
        checks = (
            (await uow.session.execute(select(ArrivalCheck).order_by(ArrivalCheck.captured_at)))
            .scalars()
            .all()
        )
    assert len(checks) == 2
    assert 290 <= checks[0].distance_m <= 310 and checks[0].within_radius is True
    assert checks[1].distance_m > 500 and checks[1].within_radius is False
    # The far fix never blocks arrival, and no raw coordinate column exists.
    assert (await _day(sessionmaker, ids["days"][1])).status == "WORKER_ARRIVED"
    assert not hasattr(checks[0], "latitude") and not hasattr(checks[0], "longitude")


async def test_mark_absent_refunds_without_honour_penalty(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, ids["days"][0])
    frozen_clock.set(day.scheduled_start_at - dt.timedelta(hours=2))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.mark_absent(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=ids["days"][0],
            now=frozen_clock.now(),
        )
    day = await _day(sessionmaker, ids["days"][0])
    assert day.status == "ABSENT" and day.worker_notified_absence is True
    await _settle_all(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, ids["days"][0])
    assert day.payment_state == "SETTLED"
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    assert await _honour_rows(sessionmaker, ids["worker"], "completed_work") == []
    assert await _score(sessionmaker, ids["worker"], "worker") == 52  # fast-accept only


async def test_finish_requires_confirmed_arrival_and_window(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day = await _day(sessionmaker, ids["days"][0])
    frozen_clock.set(day.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=ids["days"][0],
            latitude=None,
            longitude=None,
            now=frozen_clock.now(),
        )
    # Finish before any arrival confirmation refuses.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.finish(
                uow.session,
                actor_id=ids["worker"],
                work_day_id=ids["days"][0],
                now=frozen_clock.now(),
            )
    # Manual employer confirmation; the auto-confirm timer then no-ops.
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.confirm_arrival(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=ids["days"][0],
            now=frozen_clock.now(),
        )
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.arrival_auto_confirm,
        "ARRIVAL_AUTO_CONFIRM",
        ids["days"][0],
    )
    assert result.noop
    # Early finish (before end-60m) refuses even after confirmation.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(hours=2))
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.finish(
                uow.session,
                actor_id=ids["worker"],
                work_day_id=ids["days"][0],
                now=frozen_clock.now(),
            )
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.finish(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=ids["days"][0],
            now=frozen_clock.now(),
        )
    assert view["status"] == "WORK_FINISHED"
    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.execute(
                    select(WorkDayEvent).where(WorkDayEvent.work_day_id == ids["days"][0])
                )
            )
            .scalars()
            .all()
        )
    keys = {row.event_key for row in events}
    assert f"arrive:{ids['days'][0]}" in keys
    assert f"confirm-arrival:{ids['days'][0]}:employer" in keys
    assert f"finish:{ids['days'][0]}" in keys


async def _audit_actions(sessions: Any, action: str) -> list[Any]:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.created_at)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _outbox(sessions: Any, event_type: str) -> list[Any]:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(OutboxEvent)
                    .where(OutboxEvent.event_type == event_type)
                    .order_by(OutboxEvent.created_at)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def test_finish_and_approval_reminder_timers(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    frozen_clock.set(day.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=day_id,
            latitude=None,
            longitude=None,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.confirm_arrival(
            uow.session, actor_id=ids["employer"], work_day_id=day_id, now=frozen_clock.now()
        )

    # WORK_FINISH_REMINDER is due at shift end, not before, and only raises a
    # support-side alert (no invented finish, no user notification).
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=1))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.work_finish_reminder,
        "WORK_FINISH_REMINDER",
        day_id,
    )
    assert result.noop
    frozen_clock.set(day.scheduled_end_at)
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.work_finish_reminder,
        "WORK_FINISH_REMINDER",
        day_id,
    )
    assert result.result == {"reminded": True}
    assert await _audit_actions(sessionmaker, "work.finish_reminder")

    async with UnitOfWork(sessionmaker) as uow:
        await work_service.finish(
            uow.session, actor_id=ids["worker"], work_day_id=day_id, now=frozen_clock.now()
        )
    finished = await _day(sessionmaker, day_id)
    assert finished.work_finished_at is not None

    # Approval reminders fire at +12h and +22h to the employer only.
    frozen_clock.set(finished.work_finished_at + dt.timedelta(hours=11))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.approval_reminder,
        "APPROVAL_REMINDER_12H",
        day_id,
    )
    assert result.noop
    frozen_clock.set(finished.work_finished_at + dt.timedelta(hours=12))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.approval_reminder,
        "APPROVAL_REMINDER_12H",
        day_id,
    )
    assert result.result == {"reminded": True}
    frozen_clock.set(finished.work_finished_at + dt.timedelta(hours=22))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.approval_reminder,
        "APPROVAL_REMINDER_22H",
        day_id,
    )
    assert result.result == {"reminded": True}
    reminders = await _outbox(sessionmaker, "work.approval_reminder")
    assert len(reminders) == 2
    assert all(row.payload["user_id"] == str(ids["employer"]) for row in reminders)
    assert (await _day(sessionmaker, day_id)).status == "WORK_FINISHED"


async def test_work_completion_overdue_escalates_without_inventing_finish(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0], confirm=True)
    # Rewind is not possible on a finished day; use a fresh arrival-only day.
    day_id = ids["days"][0]
    # The day above is finished, so build the overdue case on a second booking
    # is wasteful: instead assert the overdue handler no-ops after finish.
    day = await _day(sessionmaker, day_id)
    assert day.work_finished_at is not None
    frozen_clock.set(day.scheduled_end_at + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.work_completion_overdue,
        "WORK_COMPLETION_OVERDUE",
        day_id,
    )
    assert result.noop
    assert (await _day(sessionmaker, day_id)).status == "WORK_FINISHED"


async def test_work_completion_overdue_marks_unfinished_day(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    frozen_clock.set(day.scheduled_start_at - dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.arrive(
            uow.session,
            actor_id=ids["worker"],
            work_day_id=day_id,
            latitude=None,
            longitude=None,
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.confirm_arrival(
            uow.session, actor_id=ids["employer"], work_day_id=day_id, now=frozen_clock.now()
        )
    # Before end+24h the handler is a no-op and invents nothing.
    frozen_clock.set(day.scheduled_end_at + dt.timedelta(hours=23))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.work_completion_overdue,
        "WORK_COMPLETION_OVERDUE",
        day_id,
    )
    assert result.noop
    frozen_clock.set(day.scheduled_end_at + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.work_completion_overdue,
        "WORK_COMPLETION_OVERDUE",
        day_id,
    )
    assert result.result == {"status": "OVERDUE"}
    day = await _day(sessionmaker, day_id)
    assert day.response_overdue is True and day.status == "ARRIVAL_CONFIRMED"
    assert day.work_finished_at is None
    assert await _audit_actions(sessionmaker, "work.completion_overdue")
    # Replay is idempotent: still one completion-overdue day event.
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.work_completion_overdue,
        "WORK_COMPLETION_OVERDUE",
        day_id,
    )
    assert result.result == {"status": "OVERDUE"}
    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.execute(
                    select(WorkDayEvent).where(
                        WorkDayEvent.event_key == f"completion-overdue:{day_id}"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(events) == 1


async def test_external_payment_reminder_and_escalation_timers(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    ids = await _record_only_booking(sessionmaker, frozen_clock)
    day_id = ids["days"][0]
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=0,
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.approved_at is not None
    approved_at = day.approved_at
    async with UnitOfWork(sessionmaker) as uow:
        record = (
            await uow.session.execute(
                select(ExternalPaymentRecord).where(ExternalPaymentRecord.work_day_id == day_id)
            )
        ).scalar_one()
        record_id = record.id

    # Reminder at approval+24h notifies both parties with update_kind=due.
    frozen_clock.set(approved_at + dt.timedelta(hours=23))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.external_payment_reminder,
        "EXTERNAL_PAYMENT_REMINDER",
        record_id,
    )
    assert result.noop
    frozen_clock.set(approved_at + dt.timedelta(hours=24))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.external_payment_reminder,
        "EXTERNAL_PAYMENT_REMINDER",
        record_id,
    )
    assert result.result == {"reminded": True}
    dues = await _outbox(sessionmaker, "external_payment.due")
    assert {row.payload["user_id"] for row in dues} == {str(ids["worker"]), str(ids["employer"])}
    assert all(row.payload.get("update_kind") == "due" for row in dues)

    # Escalation at approval+72h alerts support; silence never confirms payment.
    frozen_clock.set(approved_at + dt.timedelta(hours=71))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.external_payment_escalate,
        "EXTERNAL_PAYMENT_ESCALATE",
        record_id,
    )
    assert result.noop
    frozen_clock.set(approved_at + dt.timedelta(hours=72))
    result = await _run_handler(
        sessionmaker,
        frozen_clock,
        work_handlers.external_payment_escalate,
        "EXTERNAL_PAYMENT_ESCALATE",
        record_id,
    )
    assert result.result == {"escalated": True}
    assert await _audit_actions(sessionmaker, "work.external_payment_escalate")
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "DUE"


async def test_single_day_no_show_waits_for_employer_decision(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """A one-day job must not complete at declaration: the decision is pending."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(hours=4))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", day_id
    )
    assert result.result == {"status": "NO_SHOW"}
    # Job and assignment stay live while the reopen/cancel decision is open.
    assert (await _job(sessionmaker, ids["job"])).status == "BOOKED"
    assert (await _assignment(sessionmaker, ids["assignment"])).status == "booked"
    await _settle_all(sessionmaker, settings, frozen_clock)
    assert (await _job(sessionmaker, ids["job"])).status == "BOOKED"

    async with UnitOfWork(sessionmaker) as uow:
        outcome = await work_service.no_show_decision(
            uow.session,
            actor_id=ids["employer"],
            job_id=ids["job"],
            decision="cancel",
            now=frozen_clock.now(),
        )
    assert outcome["job_status"] == "CANCELLED"
    assert (await _assignment(sessionmaker, ids["assignment"])).status == "cancelled"
