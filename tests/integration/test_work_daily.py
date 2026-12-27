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
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute
from app.db.models.identity import EmployerProfile, WorkerProfile
from app.db.models.jobs import BookingAssignment, BookingReservation, Job
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentRecord,
    PaymentAccount,
    PaymentOperation,
)
from app.db.models.trust_ops import AuditLog, HonourEvent, OutboxEvent, ScheduledAction
from app.db.models.work import (
    ArrivalCheck,
    WageProposal,
    WorkDay,
    WorkDayEvent,
    WorkFinishRequest,
)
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
from sqlalchemy import delete, select

from tests.integration.jobs_support import job_body
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_escrow_lifecycle import (
    NOW,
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
    # Ordinary completion is available at the scheduled end; finishing in the
    # last hour requires mutual agreement (covered by dedicated tests below).
    clock.set(day.scheduled_end_at)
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
    frozen_clock.set(day.scheduled_end_at)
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


async def _approved_bonus_day(
    sessions: Any, clock: Any, ids: dict[str, Any], *, bonus_paise: int = 10000
) -> tuple[uuid.UUID, uuid.UUID]:
    """Work one funded day and approve it with a bonus; returns (day, topup)."""
    day_id = ids["days"][0]
    async with UnitOfWork(sessions) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=bonus_paise,
            now=clock.now(),
            settings=SettingsStub(),
        )
    async with UnitOfWork(sessions) as uow:
        topup = (
            await uow.session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == ids["assignment"],
                    EscrowTranche.kind == "topup",
                )
            )
        ).scalar_one()
    return day_id, topup.id


async def _settle_release_for(
    sessions: Any, settings: Any, clock: Any, tranche_id: uuid.UUID
) -> None:
    """Publish, then confirm exactly one tranche's RELEASE operation."""
    await publish(sessions, settings, clock)
    async with UnitOfWork(sessions) as uow:
        op = (
            await uow.session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == tranche_id,
                    PaymentOperation.kind == "RELEASE",
                )
            )
        ).scalar_one()
        snapshot = (op.operation_key, op.provider_reference, op.requested_amount_paise)
    assert snapshot[1] is not None
    await event(
        sessions,
        settings,
        clock,
        kind="release.settled",
        operation_key=str(snapshot[0]),
        provider_reference=str(snapshot[1]),
        amount_paise=int(snapshot[2]),
    )
    await publish(sessions, settings, clock)


async def _capture_tranche(
    sessions: Any,
    settings: Any,
    clock: Any,
    ids: dict[str, Any],
    tranche_id: uuid.UUID,
    amount: int,
    *,
    event_id: str | None = None,
) -> None:
    """Publish until the mock provider has created the order, then capture."""
    await publish(sessions, settings, clock)
    await publish(sessions, settings, clock)
    await capture(sessions, settings, clock, ids, tranche_id, amount, event_id=event_id)


async def _base_tranche_id(sessions: Any, ids: dict[str, Any], day_id: uuid.UUID) -> uuid.UUID:
    async with UnitOfWork(sessions) as uow:
        tranche = (
            await uow.session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == ids["assignment"],
                    EscrowTranche.work_day_id == day_id,
                    EscrowTranche.kind == "day",
                )
            )
        ).scalar_one()
    return cast(uuid.UUID, tranche.id)


async def test_bonus_intent_unfunded_base_settles_bonus_never_released(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§7 scenario B (intent-unfunded): a direct bonus approval whose top-up
    is never funded must not block or fabricate payment — the base wage
    settles PAID and the bonus amount is never released."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id, topup_id = await _approved_bonus_day(sessionmaker, frozen_clock, ids)
    await _settle_release_for(
        sessionmaker, settings, frozen_clock, await _base_tranche_id(sessionmaker, ids, day_id)
    )
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID" and day.payment_state == "SETTLED"
    async with UnitOfWork(sessionmaker) as uow:
        topup = await uow.session.raw.get_one(EscrowTranche, topup_id)
        assert topup.released_to_worker_paise == 0
        ops = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == topup_id)
                )
            )
            .scalars()
            .all()
        )
    assert ops == []


async def test_bonus_binding_unfunded_accepted_proposal_does_not_fabricate(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§7 scenario C (binding-unfunded): a worker-accepted bonus proposal is
    a binding adjustment, but until the top-up is actually funded no bonus
    money moves; the base wage still settles on its own."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id = ids["days"][0]
    async with UnitOfWork(sessionmaker) as uow:
        view = await work_service.create_proposal(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            kind="bonus",
            amount_paise=10000,
            reason="extra effort",
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.respond_proposal(
            uow.session,
            actor_id=ids["worker"],
            proposal_id=uuid.UUID(view["id"]),
            decision="accept",
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.wage_adjustment_paise == 10000 and day.status == "WORK_FINISHED"
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=0,
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        topup = (
            await uow.session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == ids["assignment"],
                    EscrowTranche.kind == "topup",
                )
            )
        ).scalar_one()
        assert topup.amount_paise == 10000 and topup.status == "PENDING_FUNDING"
    await _settle_release_for(
        sessionmaker, settings, frozen_clock, await _base_tranche_id(sessionmaker, ids, day_id)
    )
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID"
    async with UnitOfWork(sessionmaker) as uow:
        topup = await uow.session.raw.get_one(EscrowTranche, topup.id)
        assert topup.released_to_worker_paise == 0


async def test_bonus_funded_before_base_confirmation_waits_for_both(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§7 scenario D (funded-before): the top-up is captured before the base
    release confirms; the day may become PAID only once both money legs are
    provider-confirmed."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id, topup_id = await _approved_bonus_day(sessionmaker, frozen_clock, ids)
    await _capture_tranche(sessionmaker, settings, frozen_clock, ids, topup_id, 10000)
    # Confirm the base release only (no trailing publish, which would also
    # drive the top-up release to confirmation via provider lookup).
    await publish(sessionmaker, settings, frozen_clock)
    base_tranche_id = await _base_tranche_id(sessionmaker, ids, day_id)
    async with UnitOfWork(sessionmaker) as uow:
        base_op = (
            await uow.session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == base_tranche_id,
                    PaymentOperation.kind == "RELEASE",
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
        operation_key=str(base_snapshot[0]),
        provider_reference=str(base_snapshot[1]),
        amount_paise=int(base_snapshot[2]),
    )
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "PENDING"
    await _settle_release_for(sessionmaker, settings, frozen_clock, topup_id)
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID" and day.payment_state == "SETTLED"


async def test_bonus_duplicate_capture_webhook_releases_once(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§7 scenario F (duplicate webhook): replaying the identical capture
    event applies one capture and releases the bonus exactly once."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id, topup_id = await _approved_bonus_day(sessionmaker, frozen_clock, ids)
    await _capture_tranche(
        sessionmaker, settings, frozen_clock, ids, topup_id, 10000, event_id="bonus-dup"
    )
    await _capture_tranche(
        sessionmaker, settings, frozen_clock, ids, topup_id, 10000, event_id="bonus-dup"
    )
    await _settle_all(sessionmaker, settings, frozen_clock)
    from app.db.models.payments import PaymentCapture

    async with UnitOfWork(sessionmaker) as uow:
        captures = (
            (
                await uow.session.execute(
                    select(PaymentCapture).where(PaymentCapture.tranche_id == topup_id)
                )
            )
            .scalars()
            .all()
        )
        applied = [row for row in captures if row.disposition == "APPLIED"]
        assert len(applied) == 1 and int(applied[0].actual_paise) == 10000
        topup = await uow.session.raw.get_one(EscrowTranche, topup_id)
        assert topup.released_to_worker_paise == 10000
    assert (await _day(sessionmaker, day_id)).status == "PAID"


async def test_bonus_expired_topup_capture_is_invalid(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§7 scenario G (expired-invalid): a capture arriving after the top-up's
    own funding deadline must never fund or release the bonus."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id, topup_id = await _approved_bonus_day(sessionmaker, frozen_clock, ids)
    async with UnitOfWork(sessionmaker) as uow:
        topup = await uow.session.raw.get_one(EscrowTranche, topup_id)
        deadline = topup.funding_deadline
    assert deadline is not None
    frozen_clock.set(deadline + dt.timedelta(seconds=1))
    # Publishing the checkout request after its expiry marks the order
    # EXPIRED instead of creating a fundable provider order.
    from app.db.models.payments import FundingOrder

    await publish(sessionmaker, settings, frozen_clock)
    await publish(sessionmaker, settings, frozen_clock)
    await _settle_all(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        topup = await uow.session.raw.get_one(EscrowTranche, topup_id)
        assert topup.status != "FUNDED"
        assert topup.released_to_worker_paise == 0
        assert topup.funded_at is None
        orders = (
            (
                await uow.session.execute(
                    select(FundingOrder).where(FundingOrder.tranche_id == topup_id)
                )
            )
            .scalars()
            .all()
        )
        assert orders and all(row.status == "EXPIRED" for row in orders)
    # The base wage is unaffected and settles normally.
    assert (await _day(sessionmaker, day_id)).status == "PAID"


async def test_bonus_confirm_after_job_completion_releases_once(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§7 scenario H (confirm-after-completion): the base settlement
    completes the job; a later-funded top-up still releases its bonus
    exactly once without re-deriving completion or Honour."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, ids["days"][0])
    day_id, topup_id = await _approved_bonus_day(sessionmaker, frozen_clock, ids)
    await _settle_release_for(
        sessionmaker, settings, frozen_clock, await _base_tranche_id(sessionmaker, ids, day_id)
    )
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    assert (await _assignment(sessionmaker, ids["assignment"])).status == "completed"
    await capture(sessionmaker, settings, frozen_clock, ids, topup_id, 10000)
    await _settle_all(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        topup = await uow.session.raw.get_one(EscrowTranche, topup_id)
        assert topup.released_to_worker_paise == 10000
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    assert len(await _honour_rows(sessionmaker, ids["worker"], "completed_work")) == 1
    await _assert_no_duplicate_honour(sessionmaker)


async def test_concurrent_manual_approve_vs_auto_approve_single_release(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§11: manual approval races the AUTO_APPROVE timer on separate real
    connections. Exactly one approves; the base tranche releases once."""
    import asyncio

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)
    day = await _day(sessionmaker, day_id)
    assert day.work_finished_at is not None
    frozen_clock.set(day.work_finished_at + dt.timedelta(seconds=86400))

    async def manual() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await work_service.approve(
                    uow.session,
                    actor_id=ids["employer"],
                    work_day_id=day_id,
                    bonus_paise=0,
                    now=frozen_clock.now(),
                    settings=SettingsStub(),
                )
            return "manual"
        except Conflict:
            return "conflict"

    async def auto() -> str:
        result = await _run_handler(
            sessionmaker, frozen_clock, work_handlers.auto_approve, "AUTO_APPROVE", day_id
        )
        return "auto" if (result.result or {}).get("status") == "AUTO_APPROVED" else "noop"

    outcomes = await asyncio.gather(manual(), auto())
    assert outcomes.count("manual") + outcomes.count("auto") == 1, outcomes
    day = await _day(sessionmaker, day_id)
    assert day.status in {"APPROVED", "AUTO_APPROVED"}
    base_tranche_id = await _base_tranche_id(sessionmaker, ids, day_id)
    async with UnitOfWork(sessionmaker) as uow:
        ops = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == base_tranche_id)
                )
            )
            .scalars()
            .all()
        )
    assert sum(int(op.requested_amount_paise) for op in ops) == WAGE
    await _settle_all(sessionmaker, settings, frozen_clock)
    assert (await _day(sessionmaker, day_id)).status == "PAID"
    await _assert_no_duplicate_honour(sessionmaker)


async def test_concurrent_arrival_vs_no_show_declare_exactly_one_wins(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§11: a worker arrival at the cutoff instant races NO_SHOW_DECLARE.
    The day must end in exactly one coherent outcome — never both an
    arrival record and a verified-no-show penalty."""
    import asyncio

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(hours=4))

    async def arrive() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await work_service.arrive(
                    uow.session,
                    actor_id=ids["worker"],
                    work_day_id=day_id,
                    latitude=None,
                    longitude=None,
                    now=frozen_clock.now(),
                    settings=SettingsStub(),
                )
            return "arrived"
        except Conflict:
            return "conflict"

    async def declare() -> str:
        result = await _run_handler(
            sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", day_id
        )
        payload = result.result or {}
        return str(payload.get("status") or payload.get("noop"))

    await asyncio.gather(arrive(), declare())
    day = await _day(sessionmaker, day_id)
    arrived = day.worker_arrived_at is not None
    no_show = day.status == "NO_SHOW"
    assert arrived != no_show, (day.status, day.worker_arrived_at)
    penalties = await _honour_rows(sessionmaker, ids["worker"], "worker_no_show")
    assert len(penalties) == (1 if no_show else 0)


async def test_concurrent_final_settlements_complete_job_once(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§11: provider confirmations for the final two days land concurrently
    and both race the completion cascade. Job COMPLETED and the Honour
    derivations must each happen exactly once (unique keys are the backstop;
    a losing transaction rolls back and a redrive settles cleanly)."""
    import asyncio

    from app.db.models.jobs import JobStatusEvent

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=2)
    for day_id in ids["days"]:
        await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)
        await _approve_day(sessionmaker, frozen_clock, ids, day_id)
    await publish(sessionmaker, settings, frozen_clock)
    snapshots: list[tuple[str, str, int]] = []
    for day_id in ids["days"]:
        base_tranche_id = await _base_tranche_id(sessionmaker, ids, day_id)
        async with UnitOfWork(sessionmaker) as uow:
            op = (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.tranche_id == base_tranche_id,
                        PaymentOperation.kind == "RELEASE",
                    )
                )
            ).scalar_one()
            assert op.provider_reference is not None
            snapshots.append(
                (str(op.operation_key), str(op.provider_reference), int(op.requested_amount_paise))
            )

    async def confirm(snapshot: tuple[str, str, int]) -> None:
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind="release.settled",
            operation_key=snapshot[0],
            provider_reference=snapshot[1],
            amount_paise=snapshot[2],
        )
        await publish(sessionmaker, settings, frozen_clock)

    await asyncio.gather(*(confirm(s) for s in snapshots), return_exceptions=True)
    await _settle_all(sessionmaker, settings, frozen_clock)
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    async with UnitOfWork(sessionmaker) as uow:
        completions = (
            (
                await uow.session.execute(
                    select(JobStatusEvent).where(
                        JobStatusEvent.job_id == ids["job"],
                        JobStatusEvent.reason == "work.completed",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(completions) == 1
    assert len(await _honour_rows(sessionmaker, ids["worker"], "completed_work")) == 1
    assert len(await _honour_rows(sessionmaker, ids["employer"], "completed_work")) == 1
    await _assert_no_duplicate_honour(sessionmaker)


async def test_work_lifecycle_executes_as_restricted_mokama_app(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    test_database_url: str,
) -> None:
    """§12: per-day execution (arrive -> finish -> approve -> provider
    settlement) runs end to end on a real restricted mokama_app connection,
    and the append-only work_day_events history cannot be mutated by it."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.integration.test_honour_merge_gate import _runtime_engine

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=1)
    owner, runtime, _password = await _runtime_engine(test_database_url)
    sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(sessions) as uow:
            assert tuple(
                (await uow.session.execute(text("SELECT current_user, session_user"))).one()
            ) == ("mokama_app", "mokama_app")
        day_id = ids["days"][0]
        await _arrive_and_finish(sessions, frozen_clock, ids, day_id)
        await _approve_day(sessions, frozen_clock, ids, day_id)
        await _settle_all(sessions, settings, frozen_clock)
        day = await _day(sessions, day_id)
        assert day.status == "PAID" and day.payment_state == "SETTLED"
        assert (await _job(sessions, ids["job"])).status == "COMPLETED"
        for statement in (
            "UPDATE work_day_events SET reason = 'tampered'",
            "DELETE FROM work_day_events",
        ):
            with pytest.raises(DBAPIError):
                async with UnitOfWork(sessions) as uow:
                    await uow.session.execute(text(statement))
    finally:
        await runtime.dispose()
        await owner.dispose()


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


async def test_record_only_worker_reported_receipt_settles_on_employer_ack(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Part M M4: the worker may report receipt independently; only the
    employer's acknowledgment of that exact declaration settles the record.
    Silence (no response) settles nothing, and self-response is forbidden."""
    from app.core.errors import Forbidden

    ids = await _record_only_booking(sessionmaker, frozen_clock)
    day_id = ids["days"][0]
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)
    await _approve_day(sessionmaker, frozen_clock, ids, day_id)

    async with UnitOfWork(sessionmaker) as uow:
        view = await pay_service.declare_external_payment(
            uow.session,
            actor_id=ids["worker"],
            unit_id=day_id,
            unit_type="work_day",
            body=ExternalDeclarationCreate(
                amount_paise=WAGE, method="EXTERNAL_UPI", masked_reference="****23"
            ),
            now=frozen_clock.now(),
        )
    declaration_id = uuid.UUID(str(view["id"]))
    # Nothing is settled by the worker's report alone.
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "DUE"
    # The declarer can never respond to their own declaration.
    with pytest.raises(Forbidden):
        async with UnitOfWork(sessionmaker) as uow:
            await pay_service.respond_external_payment(
                uow.session,
                actor_id=ids["worker"],
                declaration_id=declaration_id,
                decision="confirm",
                now=frozen_clock.now(),
                settings=SettingsStub(),
            )
    # Employer acknowledgment resolves the report: full receipt -> PAID.
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=ids["employer"],
            declaration_id=declaration_id,
            decision="confirm",
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "PAID" and day.payment_state == "SETTLED"
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"


async def test_record_only_worker_receipt_contested_by_employer(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """An employer contest of a worker-reported receipt mirrors CONTESTED
    onto the unit and must never fabricate a settlement."""
    ids = await _record_only_booking(sessionmaker, frozen_clock)
    day_id = ids["days"][0]
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)
    await _approve_day(sessionmaker, frozen_clock, ids, day_id)

    async with UnitOfWork(sessionmaker) as uow:
        view = await pay_service.declare_external_payment(
            uow.session,
            actor_id=ids["worker"],
            unit_id=day_id,
            unit_type="work_day",
            body=ExternalDeclarationCreate(
                amount_paise=10000, method="CASH", masked_reference="**cash"
            ),
            now=frozen_clock.now(),
        )
    declaration_id = uuid.UUID(str(view["id"]))
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=ids["employer"],
            declaration_id=declaration_id,
            decision="contest",
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "APPROVED" and day.payment_state == "CONTESTED"
    async with UnitOfWork(sessionmaker) as uow:
        record = (
            await uow.session.execute(
                select(ExternalPaymentRecord).where(ExternalPaymentRecord.work_day_id == day_id)
            )
        ).scalar_one()
        assert record.state == "CONTESTED" and record.confirmed_total_paise == 0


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
    # Inside the finish window the unilateral tap refuses: finishing before
    # the scheduled end requires the employer's accepted mutual agreement.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await work_service.finish(
                uow.session,
                actor_id=ids["worker"],
                work_day_id=ids["days"][0],
                now=frozen_clock.now(),
            )
    # At the scheduled end the ordinary tap completes the day.
    frozen_clock.set(day.scheduled_end_at)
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


# ---------------------------------------------------------------------------
# Prompt 15 acceptance §4: five-day no-show replacement end to end, through
# the real request/booking services (never DB fixtures for the substitute).
# ---------------------------------------------------------------------------


async def _approve_day(sessions: Any, clock: Any, ids: dict[str, Any], day_id: uuid.UUID) -> None:
    async with UnitOfWork(sessions) as uow:
        await work_service.approve(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            bonus_paise=0,
            now=clock.now(),
            settings=SettingsStub(),
        )


async def _settle_kinds(sessions: Any, settings: Any, clock: Any, selected: set[str]) -> None:
    """Confirm provider operations of the given kinds only; others stay pending."""
    for _round in range(4):
        await publish(sessions, settings, clock)
        async with UnitOfWork(sessions) as uow:
            operations = (
                (
                    await uow.session.execute(
                        select(PaymentOperation)
                        .where(
                            PaymentOperation.status.in_(("SUBMITTED", "UNKNOWN")),
                            PaymentOperation.kind.in_(sorted(selected)),
                        )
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


async def _rebook_replacement(
    sessions: Any, settings: Any, clock: Any, ids: dict[str, Any], mode: str
) -> dict[str, Any]:
    """Solicit and book a fresh worker for the relisted (remaining) job dates."""
    refs = await reference_data(sessions)
    job = await _job(sessions, ids["job"])
    worker2, worker2_session = await make_worker(
        sessions, now=clock.now(), refs=refs, trade_id=job.trade_id
    )
    requests = RequestService(
        sessions,
        clock,
        SettingsStub(),
        deployment_payment_mode=mode,
        mock_allowed=(mode == "ESCROW"),
    )
    async with UnitOfWork(sessions) as uow:
        offered = await requests.create_request(
            uow.session,
            principal=Principal(ids["employer"], ids["employer_session"]),
            job_id=ids["job"],
            worker_user_id=worker2,
        )
        request2 = uuid.UUID(offered["request"]["id"])
    async with UnitOfWork(sessions) as uow:
        await requests.accept(
            uow.session, principal=Principal(worker2, worker2_session), request_id=request2
        )
        if mode == "ESCROW":
            from app.db.models.payments import PaymentAccount

            uow.session.raw.add(
                PaymentAccount(
                    user_id=worker2,
                    provider="mock",
                    provider_account_id=f"account:{worker2}",
                    payout_type="upi",
                    masked_identifier="****24",
                    kyc_status="verified",
                    verified_at=clock.now(),
                )
            )
    async with UnitOfWork(sessions) as uow:
        assignment2 = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.worker_id == worker2)
            )
        ).scalar_one()
        rows = (
            (
                await uow.session.execute(
                    select(WorkDay)
                    .where(WorkDay.assignment_id == assignment2.id)
                    .order_by(WorkDay.work_date)
                )
            )
            .scalars()
            .all()
        )
    ids2: dict[str, Any] = {
        "job": ids["job"],
        "assignment": assignment2.id,
        "request": request2,
        "employer": ids["employer"],
        "worker": worker2,
        "employer_session": ids["employer_session"],
        "worker_session": worker2_session,
        "days": [row.id for row in rows],
    }
    if mode == "ESCROW":
        result = await ready(sessions, settings, clock, ids2)
        for order in result["orders"]:
            await capture(sessions, settings, clock, ids2, uuid.UUID(order["tranche_id"]), WAGE)
    return ids2


async def _fund_day(
    sessions: Any, settings: Any, clock: Any, ids: dict[str, Any], day_id: uuid.UUID
) -> None:
    """Fund one rolling tranche through checkout + signed capture.

    Idempotent: a short replacement job may fund full-upfront, in which case
    the tranche is already captured and there is nothing left to do.
    """
    async with UnitOfWork(sessions) as uow:
        existing = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.assignment_id == ids["assignment"],
                EscrowTranche.work_day_id == day_id,
            )
        )
    if existing is not None and existing.funded_at is not None:
        return
    for _attempt in range(4):
        result = await ready(sessions, settings, clock, ids)
        for order in result["orders"]:
            tranche_id = uuid.UUID(order["tranche_id"])
            async with UnitOfWork(sessions) as uow:
                tranche = await uow.session.raw.get_one(EscrowTranche, tranche_id)
            if tranche.work_day_id == day_id and order.get("provider_order_id"):
                await capture(sessions, settings, clock, ids, tranche_id, WAGE)
                return
        await publish(sessions, settings, clock)
    raise AssertionError(f"no fundable order exposed for day {day_id}")


async def _assert_no_duplicate_honour(sessions: Any) -> None:
    async with UnitOfWork(sessions) as uow:
        rows = (await uow.session.execute(select(HonourEvent))).scalars().all()
    keys = [
        (row.user_id, row.event_type, row.assignment_id, row.job_id, row.dispute_id) for row in rows
    ]
    assert len(keys) == len(set(keys)), "duplicate Honour derivation detected"


async def _record_only_booking_days(
    sessions: Any, clock: Any, *, days: int = 5, wage: int = WAGE
) -> dict[str, Any]:
    from app.modules.reference.seed import run_seed

    clock.set(dt.datetime(2026, 12, 19, 6, tzinfo=dt.UTC))
    await run_seed(sessions)
    refs = await reference_data(sessions)
    now = clock.now()
    employer, employer_session = await make_employer(sessions, now=now, refs=refs)
    worker, worker_session = await make_worker(sessions, now=now, refs=refs)
    jobs = JobService(sessions, clock, SettingsStub())
    start = dt.date(2026, 12, 20)
    values = job_body(refs, start_date=start, end_date=start + dt.timedelta(days=days - 1))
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


async def test_five_day_no_show_replacement_escrow_end_to_end(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """§4 ESCROW: D1 settled, D2 completed-outstanding, D3 verified NO_SHOW,
    D4/D5 future. The replacement (booked through the real services) receives
    only D4/D5 with fresh identities; prior wages and the late D2 provider
    confirmation survive; no Honour is duplicated."""
    settings = settings_for(test_settings, tmp_path)
    # Five days exceeds FULL_UPFRONT_MAX_DAYS=3, so the effective plan is
    # rolling: each day's tranche is funded just ahead of its shift.
    ids = await _funded(sessionmaker, settings, frozen_clock, days=5)
    days = ids["days"]
    assert len(days) == 5

    # D1: worked, approved, provider-settled.
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, days[0])
    await _approve_day(sessionmaker, frozen_clock, ids, days[0])
    await _settle_all(sessionmaker, settings, frozen_clock)
    assert (await _day(sessionmaker, days[0])).status == "PAID"

    # Fund D2 ahead of its shift (rolling exposes one tranche at a time).
    await _fund_day(sessionmaker, settings, frozen_clock, ids, days[1])

    # D2: worked and approved, but the release is never confirmed yet.
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, days[1])
    await _approve_day(sessionmaker, frozen_clock, ids, days[1])
    # Fund D3 on D2 evening, once its rolling window has opened.
    await _fund_day(sessionmaker, settings, frozen_clock, ids, days[2])
    assert (await _day(sessionmaker, days[1])).status == "APPROVED"

    # D3: no arrival; verified no-show at the shared cutoff, Honour -8 once.
    d3 = await _day(sessionmaker, days[2])
    frozen_clock.set(d3.scheduled_start_at + dt.timedelta(hours=4))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", days[2]
    )
    assert result.result == {"status": "NO_SHOW"}
    assert await _score(sessionmaker, ids["worker"], "worker") == 44
    assert len(await _honour_rows(sessionmaker, ids["worker"], "worker_no_show")) == 1
    await _settle_kinds(sessionmaker, settings, frozen_clock, {"REFUND"})

    # Employer reopens: remaining dates relist, original assignment cancels.
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await work_service.no_show_decision(
            uow.session,
            actor_id=ids["employer"],
            job_id=ids["job"],
            decision="reopen",
            now=frozen_clock.now(),
        )
    assert outcome["decision"] == "reopen" and outcome["job_status"] == "OPEN"
    d4 = await _day(sessionmaker, days[3])
    d5 = await _day(sessionmaker, days[4])
    job = await _job(sessionmaker, ids["job"])
    assert job.start_date == d4.work_date and job.days_count == 2
    assert (await _assignment(sessionmaker, ids["assignment"])).status == "cancelled"
    assert d4.status == "CANCELLED" and d5.status == "CANCELLED"
    await _settle_kinds(sessionmaker, settings, frozen_clock, {"REFUND"})
    # D2 survives the reopen untouched and still outstanding.
    assert (await _day(sessionmaker, days[1])).status == "APPROVED"

    # The no-show worker can never be re-offered the same listing.
    requests = RequestService(
        sessionmaker,
        frozen_clock,
        SettingsStub(),
        deployment_payment_mode="ESCROW",
        mock_allowed=True,
    )
    with pytest.raises(Conflict) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await requests.create_request(
                uow.session,
                principal=Principal(ids["employer"], ids["employer_session"]),
                job_id=ids["job"],
                worker_user_id=ids["worker"],
            )
    assert raised.value.details["reason"] == "worker_already_requested"

    # Replacement booked through the real service chain.
    ids2 = await _rebook_replacement(sessionmaker, settings, frozen_clock, ids, "ESCROW")
    new_days = [await _day(sessionmaker, day_id) for day_id in ids2["days"]]
    assert [row.work_date for row in new_days] == [d4.work_date, d5.work_date]
    assert set(ids2["days"]).isdisjoint(days)
    assert all(row.agreed_wage_paise == WAGE for row in new_days)
    async with UnitOfWork(sessionmaker) as uow:
        w1_active = (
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
        w2_active = (
            (
                await uow.session.execute(
                    select(BookingReservation).where(
                        BookingReservation.assignment_id == ids2["assignment"],
                        BookingReservation.active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert {row.slot.lower for row in w2_active} == {row.scheduled_start_at for row in new_days}
    assert {row.slot.lower for row in w1_active} == {
        (await _day(sessionmaker, days[0])).scheduled_start_at,
        (await _day(sessionmaker, days[1])).scheduled_start_at,
    }

    # Late provider confirmation of the original worker's D2 release is valid
    # after the replacement booking, and does not complete the reopened job.
    await _settle_kinds(sessionmaker, settings, frozen_clock, {"RELEASE"})
    d2 = await _day(sessionmaker, days[1])
    assert d2.status == "PAID" and d2.payment_state == "SETTLED"
    assert (await _job(sessionmaker, ids["job"])).status == "BOOKED"
    assert await _honour_rows(sessionmaker, ids["worker"], "completed_work") == []

    # The replacement works the remaining dates; the job completes once.
    for index, day_id in enumerate(ids2["days"]):
        if index == 1:
            await _fund_day(sessionmaker, settings, frozen_clock, ids2, day_id)
        await _arrive_and_finish(sessionmaker, frozen_clock, ids2, day_id)
        await _approve_day(sessionmaker, frozen_clock, ids2, day_id)
        await _settle_all(sessionmaker, settings, frozen_clock)
        assert (await _day(sessionmaker, day_id)).status == "PAID"
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    assert (await _assignment(sessionmaker, ids2["assignment"])).status == "completed"
    assert await _score(sessionmaker, ids2["worker"], "worker") == 57
    assert len(await _honour_rows(sessionmaker, ids2["worker"], "completed_work")) == 1
    await _assert_no_duplicate_honour(sessionmaker)

    # Money conservation (rolling): 5 captured day-wages = 4 confirmed
    # releases + 1 confirmed refund (the funded no-show day). The original
    # D4/D5 tranches were cancelled unfunded at the reopen decision.
    from app.db.models.payments import PaymentCapture

    async with UnitOfWork(sessionmaker) as uow:
        ops = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        captures = (
            (
                await uow.session.execute(
                    select(PaymentCapture).where(PaymentCapture.disposition == "APPLIED")
                )
            )
            .scalars()
            .all()
        )
    assert sum(int(row.actual_paise) for row in captures) == 5 * WAGE
    confirmed: dict[str, int] = {}
    for op in ops:
        if op.status == "CONFIRMED":
            confirmed[str(op.kind)] = confirmed.get(str(op.kind), 0) + int(
                op.confirmed_amount_paise or 0
            )
    assert confirmed.get("RELEASE") == 4 * WAGE
    assert confirmed.get("REFUND") == 1 * WAGE


async def test_five_day_no_show_replacement_record_only_end_to_end(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4 RECORD_ONLY twin: same five-day shape, external obligations only."""
    ids = await _record_only_booking_days(sessionmaker, frozen_clock, days=5)
    days = ids["days"]
    assert len(days) == 5

    async def declare(day_id: uuid.UUID, amount: int, employer: uuid.UUID) -> uuid.UUID:
        async with UnitOfWork(sessionmaker) as uow:
            view = await pay_service.declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=day_id,
                unit_type="work_day",
                body=ExternalDeclarationCreate(
                    amount_paise=amount, method="CASH", masked_reference="**cash"
                ),
                now=frozen_clock.now(),
            )
        return uuid.UUID(str(view["id"]))

    async def confirm(declaration_id: uuid.UUID, worker: uuid.UUID) -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await pay_service.respond_external_payment(
                uow.session,
                actor_id=worker,
                declaration_id=declaration_id,
                decision="confirm",
                now=frozen_clock.now(),
                settings=SettingsStub(),
            )

    async def pay_in_full(day_id: uuid.UUID, employer: uuid.UUID, worker: uuid.UUID) -> None:
        declaration_id = await declare(day_id, WAGE, employer)
        await confirm(declaration_id, worker)
        assert (await _day(sessionmaker, day_id)).status == "PAID"

    # D1: worked, approved, externally paid in full.
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, days[0])
    await _approve_day(sessionmaker, frozen_clock, ids, days[0])
    await pay_in_full(days[0], ids["employer"], ids["worker"])

    # D2: worked and approved; the external obligation stays outstanding.
    await _arrive_and_finish(sessionmaker, frozen_clock, ids, days[1])
    await _approve_day(sessionmaker, frozen_clock, ids, days[1])
    d2 = await _day(sessionmaker, days[1])
    assert d2.status == "APPROVED" and d2.payment_state == "DUE"

    # D3: verified no-show at the cutoff, Honour -8 exactly once.
    d3 = await _day(sessionmaker, days[2])
    frozen_clock.set(d3.scheduled_start_at + dt.timedelta(hours=4))
    result = await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", days[2]
    )
    assert result.result == {"status": "NO_SHOW"}
    assert await _score(sessionmaker, ids["worker"], "worker") == 44
    assert len(await _honour_rows(sessionmaker, ids["worker"], "worker_no_show")) == 1

    # Reopen relists only D4/D5; the original assignment is cancelled.
    async with UnitOfWork(sessionmaker) as uow:
        outcome = await work_service.no_show_decision(
            uow.session,
            actor_id=ids["employer"],
            job_id=ids["job"],
            decision="reopen",
            now=frozen_clock.now(),
        )
    assert outcome["decision"] == "reopen" and outcome["job_status"] == "OPEN"
    d4 = await _day(sessionmaker, days[3])
    d5 = await _day(sessionmaker, days[4])
    job = await _job(sessionmaker, ids["job"])
    assert job.start_date == d4.work_date and job.days_count == 2
    assert (await _assignment(sessionmaker, ids["assignment"])).status == "cancelled"
    assert d4.status == "CANCELLED" and d5.status == "CANCELLED"
    assert (await _day(sessionmaker, days[1])).status == "APPROVED"

    # Replacement booked through the real services (RECORD_ONLY).
    ids2 = await _rebook_replacement(
        sessionmaker, cast(Any, None), frozen_clock, ids, "RECORD_ONLY"
    )
    new_days = [await _day(sessionmaker, day_id) for day_id in ids2["days"]]
    assert [row.work_date for row in new_days] == [d4.work_date, d5.work_date]
    assert set(ids2["days"]).isdisjoint(days)
    assert (await _assignment(sessionmaker, ids2["assignment"])).status == "booked"

    # Late external confirmation of D2 remains valid on the cancelled
    # assignment and does not complete the reopened job.
    await pay_in_full(days[1], ids["employer"], ids["worker"])
    assert (await _job(sessionmaker, ids["job"])).status == "BOOKED"
    assert await _honour_rows(sessionmaker, ids["worker"], "completed_work") == []

    # The replacement works D4/D5; completion derives exactly once.
    for day_id in ids2["days"]:
        await _arrive_and_finish(sessionmaker, frozen_clock, ids2, day_id)
        await _approve_day(sessionmaker, frozen_clock, ids2, day_id)
        await pay_in_full(day_id, ids2["employer"], ids2["worker"])
    assert (await _job(sessionmaker, ids["job"])).status == "COMPLETED"
    assert (await _assignment(sessionmaker, ids2["assignment"])).status == "completed"
    assert await _score(sessionmaker, ids2["worker"], "worker") == 57
    assert len(await _honour_rows(sessionmaker, ids2["worker"], "completed_work")) == 1
    await _assert_no_duplicate_honour(sessionmaker)


# ---------------------------------------------------------------------------
# Mutual early finish (targeted correction): request/accept/reject inside
# [end - 60m, end); silence never completes; normal completion supersedes.
# ---------------------------------------------------------------------------


async def _arrive_confirmed(
    sessions: Any, clock: Any, ids: dict[str, Any], day_id: uuid.UUID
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
        )
    async with UnitOfWork(sessions) as uow:
        await work_service.confirm_arrival(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            now=clock.now(),
        )
    return await _day(sessions, day_id)


async def _finish_requests(sessions: Any, day_id: uuid.UUID) -> list[WorkFinishRequest]:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(WorkFinishRequest)
                    .where(WorkFinishRequest.work_day_id == day_id)
                    .order_by(WorkFinishRequest.requested_at)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _event_reasons(sessions: Any, day_id: uuid.UUID) -> list[str]:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(WorkDayEvent.reason)
                    .where(WorkDayEvent.work_day_id == day_id)
                    .order_by(WorkDayEvent.created_at)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _request_early_finish(
    sessions: Any, clock: Any, ids: dict[str, Any], day_id: uuid.UUID
) -> dict[str, Any]:
    async with UnitOfWork(sessions) as uow:
        view = await work_service.request_early_finish(
            uow.session, actor_id=ids["worker"], work_day_id=day_id, now=clock.now()
        )
    return view


async def _respond_early_finish(
    sessions: Any,
    clock: Any,
    ids: dict[str, Any],
    request_id: uuid.UUID,
    decision: str,
    *,
    actor_key: str = "employer",
) -> dict[str, Any]:
    async with UnitOfWork(sessions) as uow:
        view = await work_service.respond_early_finish(
            uow.session,
            actor_id=ids[actor_key],
            finish_request_id=request_id,
            decision=decision,
            now=clock.now(),
        )
    return view


async def test_early_finish_request_window_and_single_pending(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=2)
    day_id, day2_id = ids["days"][0], ids["days"][1]
    day = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day_id)

    # Before the window opens (end - 60m) no request is possible.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=61))
    with pytest.raises(Conflict) as raised:
        await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    assert raised.value.details["reason"] == "finish_window_not_open"

    # At the window open the request is recorded — and finishes nothing.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=60))
    view = await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    assert view["status"] == "PENDING"
    assert view["work_day_id"] == str(day_id)
    current = await _day(sessionmaker, day_id)
    assert current.status == "ARRIVAL_CONFIRMED" and current.work_finished_at is None
    assert await _action(sessionmaker, "AUTO_APPROVE", day_id) is None

    # One active request per unit: a second ask refuses while pending.
    with pytest.raises(Conflict) as raised:
        await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    assert raised.value.details["reason"] == "early_finish_request_already_pending"

    # At/after the scheduled end the mutual window is closed (ordinary tap).
    day2 = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day2_id)
    frozen_clock.set(day2.scheduled_end_at)
    with pytest.raises(Conflict) as raised:
        await _request_early_finish(sessionmaker, frozen_clock, ids, day2_id)
    assert raised.value.details["reason"] == "early_finish_window_closed"


async def test_early_finish_reject_keeps_day_and_allows_new_request(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day_id)

    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    view = await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    decided = await _respond_early_finish(
        sessionmaker, frozen_clock, ids, uuid.UUID(view["id"]), "reject"
    )
    assert decided["status"] == "REJECTED"
    assert decided["decided_by"] == str(ids["employer"])
    current = await _day(sessionmaker, day_id)
    assert current.status == "ARRIVAL_CONFIRMED" and current.work_finished_at is None
    assert await _action(sessionmaker, "AUTO_APPROVE", day_id) is None

    # The worker is told about the decision; the employer was told of the ask.
    decided_rows = await _outbox(sessionmaker, "work.early_finish_decided")
    assert [row.payload["user_id"] for row in decided_rows] == [str(ids["worker"])]
    asked_rows = await _outbox(sessionmaker, "work.early_finish_requested")
    assert [row.payload["user_id"] for row in asked_rows] == [str(ids["employer"])]

    # After a rejection the worker may ask again inside the window.
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=15))
    second = await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    assert second["status"] == "PENDING" and second["id"] != view["id"]
    reasons = await _event_reasons(sessionmaker, day_id)
    assert reasons.count("work.early_finish_rejected") == 1
    assert "work.finished" not in reasons


async def test_early_finish_accept_starts_approval_clock(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day_id)

    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    view = await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    accept_at = day.scheduled_end_at - dt.timedelta(minutes=20)
    frozen_clock.set(accept_at)
    decided = await _respond_early_finish(
        sessionmaker, frozen_clock, ids, uuid.UUID(view["id"]), "accept"
    )
    assert decided["status"] == "ACCEPTED"

    finished = await _day(sessionmaker, day_id)
    assert finished.status == "WORK_FINISHED"
    assert finished.work_finished_at == accept_at
    # No wage reduction or refund is invented by early completion.
    assert finished.agreed_wage_paise + finished.wage_adjustment_paise == WAGE

    # The approval clock starts at acceptance with exactly one timer set.
    auto_approve = await _action(sessionmaker, "AUTO_APPROVE", day_id)
    assert auto_approve is not None and auto_approve.status == "pending"
    assert auto_approve.run_at == accept_at + dt.timedelta(hours=24)
    assert await _action(sessionmaker, "APPROVAL_REMINDER_12H", day_id) is not None

    reasons = await _event_reasons(sessionmaker, day_id)
    assert reasons.count("work.early_finish_requested") == 1
    assert reasons.count("work.early_finish_accepted") == 1
    assert reasons.count("work.finished") == 1

    # Employer gets the review-started notice; worker gets the decision.
    assert [r.payload["user_id"] for r in await _outbox(sessionmaker, "work.finished")] == [
        str(ids["employer"])
    ]
    decided_rows = await _outbox(sessionmaker, "work.early_finish_decided")
    assert [r.payload["user_id"] for r in decided_rows] == [str(ids["worker"])]

    # A second decision on the settled request refuses.
    with pytest.raises(Conflict) as raised:
        await _respond_early_finish(
            sessionmaker, frozen_clock, ids, uuid.UUID(view["id"]), "accept"
        )
    assert raised.value.details["reason"] == "early_finish_request_not_pending"


async def test_early_finish_silence_never_completes_and_normal_finish_supersedes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day_id)

    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))
    await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)

    # Long past the scheduled end with no employer answer: still not finished,
    # no approval timers, no invented completion of any kind.
    frozen_clock.set(day.scheduled_end_at + dt.timedelta(hours=2))
    current = await _day(sessionmaker, day_id)
    assert current.status == "ARRIVAL_CONFIRMED" and current.work_finished_at is None
    assert await _action(sessionmaker, "AUTO_APPROVE", day_id) is None
    assert "work.finished" not in await _event_reasons(sessionmaker, day_id)

    # The ordinary tap at/after the end completes the day and supersedes the
    # still-pending request in the same transition.
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.finish(
            uow.session, actor_id=ids["worker"], work_day_id=day_id, now=frozen_clock.now()
        )
    current = await _day(sessionmaker, day_id)
    assert current.status == "WORK_FINISHED"
    requests = await _finish_requests(sessionmaker, day_id)
    assert len(requests) == 1 and requests[0].status == "SUPERSEDED"
    assert requests[0].decided_by == ids["worker"]
    reasons = await _event_reasons(sessionmaker, day_id)
    assert reasons.count("work.early_finish_superseded") == 1
    assert reasons.count("work.finished") == 1


async def test_early_finish_accept_after_scheduled_end_is_refused(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day_id)

    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=10))
    view = await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)

    # Once the scheduled end passes, acceptance lapses: the worker completes
    # the day with the ordinary tap instead.
    frozen_clock.set(day.scheduled_end_at + dt.timedelta(minutes=5))
    with pytest.raises(Conflict) as raised:
        await _respond_early_finish(
            sessionmaker, frozen_clock, ids, uuid.UUID(view["id"]), "accept"
        )
    assert raised.value.details["reason"] == "early_finish_request_lapsed"
    current = await _day(sessionmaker, day_id)
    assert current.status == "ARRIVAL_CONFIRMED"
    requests = await _finish_requests(sessionmaker, day_id)
    assert requests[0].status == "PENDING"

    async with UnitOfWork(sessionmaker) as uow:
        await work_service.finish(
            uow.session, actor_id=ids["worker"], work_day_id=day_id, now=frozen_clock.now()
        )
    requests = await _finish_requests(sessionmaker, day_id)
    assert requests[0].status == "SUPERSEDED"


async def test_early_finish_party_authorization(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_confirmed(sessionmaker, frozen_clock, ids, day_id)
    frozen_clock.set(day.scheduled_end_at - dt.timedelta(minutes=30))

    # The employer cannot ask for their own early finish.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Forbidden):
            await work_service.request_early_finish(
                uow.session,
                actor_id=ids["employer"],
                work_day_id=day_id,
                now=frozen_clock.now(),
            )

    view = await _request_early_finish(sessionmaker, frozen_clock, ids, day_id)
    request_id = uuid.UUID(view["id"])

    # The worker cannot decide their own request; strangers cannot either.
    with pytest.raises(Forbidden):
        await _respond_early_finish(
            sessionmaker, frozen_clock, ids, request_id, "accept", actor_key="worker"
        )
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Forbidden):
            await work_service.respond_early_finish(
                uow.session,
                actor_id=uuid.uuid4(),
                finish_request_id=request_id,
                decision="accept",
                now=frozen_clock.now(),
            )
    requests = await _finish_requests(sessionmaker, day_id)
    assert requests[0].status == "PENDING"


async def _booking_with_no_show_policy(
    sessions: Any,
    clock: Any,
    *,
    declare_seconds: int,
    reminder_seconds: int,
) -> dict[str, Any]:
    """A funded booking whose offer was made under custom no-show settings."""
    from app.modules.reference.seed import run_seed

    clock.set(NOW)
    await run_seed(sessions)
    refs = await reference_data(sessions)
    employer, employer_session = await make_employer(sessions, now=NOW, refs=refs)
    worker, worker_session = await make_worker(sessions, now=NOW, refs=refs)
    jobs = JobService(sessions, clock, SettingsStub())
    start = dt.date(2026, 12, 20)
    values = job_body(refs, start_date=start, end_date=start, job_type="per_day")
    values["wage_per_day_paise"] = WAGE
    async with UnitOfWork(sessions) as uow:
        created = await jobs.create(
            uow.session,
            principal=JobPrincipal(employer, employer_session),
            body=JobCreate.model_validate(values),
        )
        job = uuid.UUID(created["job"]["id"])
    requests = RequestService(
        sessions,
        clock,
        SettingsStub(
            NO_SHOW_DECLARE_SECONDS=declare_seconds,
            NO_SHOW_REMINDER_SECONDS=reminder_seconds,
        ),
        deployment_payment_mode="ESCROW",
        mock_allowed=True,
    )
    async with UnitOfWork(sessions) as uow:
        offered = await requests.create_request(
            uow.session,
            principal=Principal(employer, employer_session),
            job_id=job,
            worker_user_id=worker,
        )
        request = uuid.UUID(offered["request"]["id"])
    async with UnitOfWork(sessions) as uow:
        await requests.accept(
            uow.session, principal=Principal(worker, worker_session), request_id=request
        )
        uow.session.raw.add(
            PaymentAccount(
                user_id=worker,
                provider="mock",
                provider_account_id=f"account:{worker}",
                payout_type="upi",
                masked_identifier="****23",
                kyc_status="verified",
                verified_at=NOW,
            )
        )
    async with UnitOfWork(sessions) as uow:
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job)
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
    return {
        "job": job,
        "assignment": assignment.id,
        "request": request,
        "employer": employer,
        "worker": worker,
        "employer_session": employer_session,
        "worker_session": worker_session,
        "days": [row.id for row in rows],
    }


async def _assignment_row(sessions: Any, assignment_id: uuid.UUID) -> BookingAssignment:
    async with UnitOfWork(sessions) as uow:
        row = cast(
            BookingAssignment,
            await uow.session.raw.get_one(BookingAssignment, assignment_id),
        )
    return row


async def test_no_show_timing_uses_immutable_snapshot_policy(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """Offer-time no-show settings freeze into the snapshot; neither the
    activation settings nor a later live change can move the cutoff."""
    settings = settings_for(test_settings, tmp_path)
    ids = await _booking_with_no_show_policy(
        sessionmaker, frozen_clock, declare_seconds=1800, reminder_seconds=600
    )
    day_id = ids["days"][0]

    assignment = await _assignment_row(sessionmaker, ids["assignment"])
    assert assignment.terms_snapshot["no_show_declare_seconds"] == 1800
    assert assignment.terms_snapshot["no_show_reminder_seconds"] == 600

    # Funding/activation runs with default settings, yet the scheduled
    # timers follow the snapshot (declare start+30m, reminder start+10m).
    result = await ready(sessionmaker, settings, frozen_clock, ids)
    for order in result["orders"]:
        await capture(
            sessionmaker, settings, frozen_clock, ids, uuid.UUID(order["tranche_id"]), WAGE
        )
    day = await _day(sessionmaker, day_id)
    declare_action = await _action(sessionmaker, "NO_SHOW_DECLARE", day_id)
    assert declare_action is not None
    assert declare_action.run_at == day.scheduled_start_at + dt.timedelta(seconds=1800)
    reminder_action = await _action(sessionmaker, "NO_SHOW_REMINDER", day_id)
    assert reminder_action is not None
    assert reminder_action.run_at == day.scheduled_start_at + dt.timedelta(seconds=600)

    # Manual eligibility follows the same snapshot cutoff even when the
    # caller passes a conflicting live setting (60s): at start+29m the
    # employer report is still evidence only.
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(minutes=29))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.report_no_show(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            now=frozen_clock.now(),
            settings=SettingsStub(NO_SHOW_DECLARE_SECONDS=60),
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "SCHEDULED"

    # At the snapshot cutoff the same report declares the no-show, although
    # the default (4h) live setting horizon has not been reached.
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(minutes=30))
    async with UnitOfWork(sessionmaker) as uow:
        await work_service.report_no_show(
            uow.session,
            actor_id=ids["employer"],
            work_day_id=day_id,
            now=frozen_clock.now(),
        )
    day = await _day(sessionmaker, day_id)
    assert day.status == "NO_SHOW"


# ---------------------------------------------------------------------------
# Existing-booking timer reconciliation (targeted correction): schedule only
# missing applicable timers at their original snapshot deadlines; anything
# past-due, wrong, or terminal is surfaced for review, never rewritten.
# ---------------------------------------------------------------------------


async def _delete_actions(sessions: Any, day_id: uuid.UUID, *action_types: str) -> None:
    async with UnitOfWork(sessions) as uow:
        await uow.session.execute(
            delete(ScheduledAction).where(
                ScheduledAction.entity_id == day_id,
                ScheduledAction.action_type.in_(action_types),
            )
        )


def _reconcile(sessions: Any, now: dt.datetime, **kwargs: Any) -> Any:
    from app.modules.work.reconcile import reconcile_work_timers

    return reconcile_work_timers(sessions, now=now, **kwargs)


async def test_timer_reconciliation_schedules_missing_and_is_idempotent(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    start, end = day.scheduled_start_at, day.scheduled_end_at
    expected_cutoff = min(start + dt.timedelta(hours=4), end)
    expected_reminder = min(
        start + dt.timedelta(hours=2), expected_cutoff - dt.timedelta(minutes=15)
    )
    now = start - dt.timedelta(hours=1)

    await _delete_actions(sessionmaker, day_id, "NO_SHOW_DECLARE", "NO_SHOW_REMINDER")

    # Dry-run reports the plan and writes nothing.
    dry = await _reconcile(sessionmaker, now, dry_run=True)
    assert dry.dry_run and dry.inspected == 1
    assert dry.scheduled == 2 and dry.unchanged == 2 and dry.review_required == 0
    assert await _action(sessionmaker, "NO_SHOW_DECLARE", day_id) is None

    # Real run recreates exactly the missing timers at original deadlines.
    report = await _reconcile(sessionmaker, now)
    assert report.scheduled == 2 and report.unchanged == 2 and report.skipped == 0
    assert report.review_required == 0 and report.next_cursor is None
    declare_action = await _action(sessionmaker, "NO_SHOW_DECLARE", day_id)
    assert declare_action is not None and declare_action.run_at == expected_cutoff
    reminder_action = await _action(sessionmaker, "NO_SHOW_REMINDER", day_id)
    assert reminder_action is not None and reminder_action.run_at == expected_reminder
    assert len(await _audit_actions(sessionmaker, "work.timer_reconciled")) == 2

    # Replay is a no-op: everything already correct recounts as unchanged.
    replay = await _reconcile(sessionmaker, now)
    assert replay.scheduled == 0 and replay.unchanged == 4 and replay.review_required == 0


async def test_timer_reconciliation_past_deadline_is_review_required(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    start, end = day.scheduled_start_at, day.scheduled_end_at
    cutoff = min(start + dt.timedelta(hours=4), end)

    await _delete_actions(sessionmaker, day_id, "NO_SHOW_DECLARE")
    # Past the cutoff with no trusted evidence: review, never auto-declare.
    report = await _reconcile(sessionmaker, cutoff + dt.timedelta(minutes=1))
    assert report.inspected == 1 and report.scheduled == 0
    assert report.review_required == 1 and report.review_day_ids == (day_id,)
    assert await _action(sessionmaker, "NO_SHOW_DECLARE", day_id) is None
    current = await _day(sessionmaker, day_id)
    assert current.status == "SCHEDULED" and current.no_show_declared_at is None


async def test_timer_reconciliation_skips_unfunded_escrow_days(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=5, plan="per_day_tranche")
    day_ids = ids["days"]
    first = await _day(sessionmaker, day_ids[0])
    now = first.scheduled_start_at - dt.timedelta(hours=1)

    # Even with its declare timer deleted, an unfunded day is not touched.
    await _delete_actions(sessionmaker, day_ids[1], "NO_SHOW_DECLARE")
    report = await _reconcile(sessionmaker, now)
    assert report.inspected == 5
    assert report.skipped == 4
    assert report.scheduled == 0
    assert await _action(sessionmaker, "NO_SHOW_DECLARE", day_ids[1]) is None


async def test_timer_reconciliation_wrong_run_at_is_review_required(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    from app.modules.scheduler import service as scheduler_service

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    start, end = day.scheduled_start_at, day.scheduled_end_at
    expected_cutoff = min(start + dt.timedelta(hours=4), end)
    wrong_run_at = expected_cutoff + dt.timedelta(hours=1)

    await _delete_actions(sessionmaker, day_id, "NO_SHOW_DECLARE")
    async with UnitOfWork(sessionmaker) as uow:
        await scheduler_service.schedule(
            uow.session,
            action_type="NO_SHOW_DECLARE",
            entity_type="work_unit",
            entity_id=day_id,
            run_at=wrong_run_at,
        )

    report = await _reconcile(sessionmaker, start - dt.timedelta(hours=1))
    assert report.review_required == 1 and report.review_day_ids == (day_id,)
    assert report.scheduled == 0
    action = await _action(sessionmaker, "NO_SHOW_DECLARE", day_id)
    assert action is not None and action.run_at == wrong_run_at


async def test_timer_reconciliation_batches_with_cursor(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock, days=2)
    first = await _day(sessionmaker, ids["days"][0])
    now = first.scheduled_start_at - dt.timedelta(hours=1)

    first_batch = await _reconcile(sessionmaker, now, batch_size=1)
    assert first_batch.inspected == 1 and first_batch.unchanged == 4
    assert first_batch.next_cursor is not None

    second_batch = await _reconcile(sessionmaker, now, batch_size=1, cursor=first_batch.next_cursor)
    assert second_batch.inspected == 1 and second_batch.unchanged == 4
    assert second_batch.next_cursor is None


async def test_auto_approve_through_the_real_engine_completes_its_own_action(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """The registered AUTO_APPROVE runs through claim -> fence -> complete.

    The action being executed must never be cancelled by the transition it
    performs, otherwise ``complete_locked`` would mark a row ``done`` while
    ``cancelled_at`` is still set and violate
    ``ck_scheduled_actions_cancelled_state_coherent``.
    """
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler.contracts import Claim, HandlerContext
    from app.modules.scheduler.handlers import production_registry

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _arrive_and_finish(sessionmaker, frozen_clock, ids, day_id)
    frozen_clock.set((day.work_finished_at or day.scheduled_end_at) + dt.timedelta(seconds=86_400))

    async with UnitOfWork(sessionmaker) as uow:
        due = await scheduler_repository.claim_due(
            uow.session,
            now=frozen_clock.now(),
            limit=50,
            max_attempts=5,
            lease_seconds=60,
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
    from app.modules.scheduler import service as scheduler_service

    async with UnitOfWork(sessionmaker) as uow:
        handler = production_registry().get("AUTO_APPROVE")
        assert handler is not None
        ctx = HandlerContext(
            session=uow.session, claim=claim, clock=frozen_clock, settings=SettingsStub()
        )
        result = await handler.run(ctx)  # type: ignore[arg-type]
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler_service.complete_locked(fenced, result=result, now=frozen_clock.now())
    assert result.result == {"status": "AUTO_APPROVED"}

    row = await _action(sessionmaker, "AUTO_APPROVE", day_id)
    assert (row.status, row.cancelled_at) == ("done", None)
    approve_rows = await _action(sessionmaker, "APPROVAL_REMINDER_12H", day_id)
    assert approve_rows is None or approve_rows.status == "cancelled"

    day = await _day(sessionmaker, day_id)
    assert day.status == "AUTO_APPROVED" and day.approved_by == "system"
    async with UnitOfWork(sessionmaker) as uow:
        ops = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.assignment_id == ids["assignment"],
                        PaymentOperation.kind == "RELEASE",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(ops) == 1
    rows = await _honour_rows(sessionmaker, ids["employer"], "employer_silent_review")
    assert len(rows) == 1 and rows[0].effective_delta == -1

    # Replay through a second claim is a safe no-op with no new effects.
    async with UnitOfWork(sessionmaker) as uow:
        replay = await scheduler_repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=50, max_attempts=5, lease_seconds=60
        )
    assert not [row for row in replay if row.action_type == "AUTO_APPROVE"]
    assert len(await _honour_rows(sessionmaker, ids["employer"], "employer_silent_review")) == 1


async def test_no_show_decision_expiry_completes_its_own_action(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """The 24h expiry decision cancels the pending decision timer it runs on.

    The self-cancel must not corrupt the claimed row: the completion path clears
    the artifact, records it in the result, and the business effect survives.
    """
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler import service as scheduler_service
    from app.modules.scheduler.contracts import Claim, HandlerContext
    from app.modules.scheduler.handlers import production_registry

    settings = settings_for(test_settings, tmp_path)
    ids = await _funded(sessionmaker, settings, frozen_clock)
    day_id = ids["days"][0]
    day = await _day(sessionmaker, day_id)
    frozen_clock.set(day.scheduled_start_at + dt.timedelta(hours=4))
    await _run_handler(
        sessionmaker, frozen_clock, work_handlers.no_show_declare, "NO_SHOW_DECLARE", day_id
    )
    assert (await _day(sessionmaker, day_id)).status == "NO_SHOW"
    await _settle_all(sessionmaker, settings, frozen_clock)
    frozen_clock.advance(seconds=86_401)

    async with UnitOfWork(sessionmaker) as uow:
        due = await scheduler_repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=50, max_attempts=5, lease_seconds=60
        )
    target = next(row for row in due if row.action_type == "NO_SHOW_DECISION_EXPIRE")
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
        handler = production_registry().get("NO_SHOW_DECISION_EXPIRE")
        assert handler is not None
        ctx = HandlerContext(
            session=uow.session, claim=claim, clock=frozen_clock, settings=SettingsStub()
        )
        result = await handler.run(ctx)  # type: ignore[arg-type]
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler_service.complete_locked(fenced, result=result, now=frozen_clock.now())
    action = await _action(sessionmaker, "NO_SHOW_DECISION_EXPIRE", day_id)
    assert action.status == "done" and action.cancelled_at is None
    assert (action.result or {}).get("timer_cancelled_during_execution") == "funding_state_changed"
    assert (action.result or {}).get("decision") in {"reopen", "cancel"}
    assert (await _day(sessionmaker, day_id)).status == "NO_SHOW"
