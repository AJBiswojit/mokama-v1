"""HTTP-facing Prompt 15 daily-work operations.

Each function runs inside the caller's idempotency transaction: lock the
canonical chain (job → assignment → work unit), verify the actor is the
assignment party for that side, recheck live role authority under lock, then
delegate to the shared lifecycle transition. Authorization failures are
explicit (`Forbidden` with a stable reason); no endpoint trusts the JWT role
claim alone.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import select

from app.core.errors import Conflict, Forbidden, NotFound
from app.core.uow import TransactionSession
from app.db.models.identity import User
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.work import ArrivalCheck, WageProposal, WorkDay, WorkFinishRequest
from app.modules.work import lifecycle
from app.modules.work.repository import (
    lock_actor_role,
    lock_finish_request_chain,
    lock_proposal_chain,
    lock_work_chain,
)


def work_day_view(day: WorkDay) -> dict[str, Any]:
    return {
        "id": str(day.id),
        "assignment_id": str(day.assignment_id),
        "job_id": str(day.job_id),
        "work_date": day.work_date.isoformat(),
        "scheduled_start_at": day.scheduled_start_at.isoformat(),
        "scheduled_end_at": day.scheduled_end_at.isoformat(),
        "status": day.status,
        "payment_state": day.payment_state,
        "agreed_wage_paise": day.agreed_wage_paise,
        "wage_adjustment_paise": day.wage_adjustment_paise,
        "due_paise": day.agreed_wage_paise + day.wage_adjustment_paise,
        "worker_arrived_at": day.worker_arrived_at.isoformat() if day.worker_arrived_at else None,
        "arrival_confirmed_at": (
            day.arrival_confirmed_at.isoformat() if day.arrival_confirmed_at else None
        ),
        "arrival_confirmed_by": day.arrival_confirmed_by,
        "worker_notified_absence": day.worker_notified_absence,
        "work_finished_at": day.work_finished_at.isoformat() if day.work_finished_at else None,
        "approved_at": day.approved_at.isoformat() if day.approved_at else None,
        "approved_by": day.approved_by,
        "no_show_declared_at": (
            day.no_show_declared_at.isoformat() if day.no_show_declared_at else None
        ),
        "response_overdue": day.response_overdue,
    }


def finish_request_view(request: WorkFinishRequest) -> dict[str, Any]:
    return {
        "id": str(request.id),
        "assignment_id": str(request.assignment_id),
        "work_day_id": str(request.work_day_id),
        "requested_by": str(request.requested_by),
        "status": request.status,
        "requested_at": request.requested_at.isoformat(),
        "decided_at": request.decided_at.isoformat() if request.decided_at else None,
        "decided_by": str(request.decided_by) if request.decided_by else None,
    }


def proposal_view(proposal: WageProposal) -> dict[str, Any]:
    return {
        "id": str(proposal.id),
        "assignment_id": str(proposal.assignment_id),
        "work_day_id": str(proposal.work_day_id) if proposal.work_day_id else None,
        "kind": proposal.kind,
        "amount_paise": proposal.amount_paise,
        "reason": proposal.reason,
        "status": proposal.status,
        "expires_at": proposal.expires_at.isoformat(),
        "responded_at": proposal.responded_at.isoformat() if proposal.responded_at else None,
    }


def _require_worker(assignment: BookingAssignment, actor_id: uuid.UUID) -> None:
    if actor_id != assignment.worker_id:
        raise Forbidden(details={"reason": "not_assignment_worker"})


def _require_employer(assignment: BookingAssignment, actor_id: uuid.UUID) -> None:
    if actor_id != assignment.employer_id:
        raise Forbidden(details={"reason": "not_assignment_employer"})


async def _lock_account(session: TransactionSession, user_id: uuid.UUID) -> User:
    """Account-level check for restricted wage access (Part M C17)."""
    user = cast(
        User | None,
        await session.scalar(select(User).where(User.id == user_id).with_for_update()),
    )
    if user is None or user.deleted_at is not None:
        raise Forbidden(details={"reason": "account_unavailable"})
    return user


async def arrive(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    latitude: float | None,
    longitude: float | None,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    await lifecycle.record_arrival(
        session,
        job,
        assignment,
        day,
        actor_id=actor_id,
        now=now,
        settings=settings,
        latitude=latitude,
        longitude=longitude,
    )
    return work_day_view(day)


async def confirm_arrival(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    await lifecycle.confirm_arrival(
        session,
        job,
        assignment,
        day,
        actor_kind="employer",
        actor_id=actor_id,
        now=now,
    )
    return work_day_view(day)


async def finish(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    await lifecycle.record_finish(
        session, job, assignment, day, actor_id=actor_id, now=now, settings=settings
    )
    return work_day_view(day)


async def request_early_finish(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    request = await lifecycle.request_early_finish(
        session, job, assignment, day, actor_id=actor_id, now=now
    )
    return finish_request_view(request)


async def respond_early_finish(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    finish_request_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day, request = await lock_finish_request_chain(session, finish_request_id)
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    await lifecycle.respond_early_finish(
        session,
        job,
        assignment,
        day,
        request,
        actor_id=actor_id,
        decision=decision,
        now=now,
        settings=settings,
    )
    return finish_request_view(request)


async def approve(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    bonus_paise: int,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    result = await lifecycle.approve_day(
        session,
        job,
        assignment,
        day,
        actor_kind="employer",
        actor_id=actor_id,
        now=now,
        settings=settings,
        bonus_paise=bonus_paise,
    )
    view = work_day_view(day)
    view["due_paise"] = result["due_paise"]
    if "bonus_topup" in result:
        view["bonus_topup"] = result["bonus_topup"]
    return view


async def mark_absent(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    await lifecycle.mark_absent(
        session, job, assignment, day, actor_id=actor_id, now=now, settings=settings
    )
    return work_day_view(day)


async def report_no_show(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    await lifecycle.report_no_show(
        session, job, assignment, day, actor_id=actor_id, now=now, settings=settings
    )
    return work_day_view(day)


async def create_proposal(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID,
    kind: str,
    amount_paise: int,
    reason: str | None,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day = await lock_work_chain(session, work_day_id)
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    proposal = await lifecycle.create_wage_proposal(
        session,
        job,
        assignment,
        day,
        actor_id=actor_id,
        kind=kind,
        amount_paise=amount_paise,
        reason=reason,
        now=now,
        settings=settings,
    )
    return proposal_view(proposal)


async def respond_proposal(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    proposal_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job, assignment, day, proposal = await lock_proposal_chain(session, proposal_id)
    _require_worker(assignment, actor_id)
    # Wage-protection access survives role suspension (Part M C17): only the
    # account itself must be available.
    await _lock_account(session, actor_id)
    await lifecycle.respond_wage_proposal(
        session,
        job,
        assignment,
        day,
        proposal,
        actor_id=actor_id,
        decision=decision,
        now=now,
        settings=settings,
    )
    return proposal_view(proposal)


async def no_show_decision(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    job_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(
            BookingAssignment.job_id == job.id,
            BookingAssignment.status.in_(("booked", "in_progress")),
        )
        .with_for_update()
    )
    if assignment is None:
        raise Conflict(details={"reason": "no_live_assignment"})
    _require_employer(assignment, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    return await lifecycle.decide_no_show(
        session,
        job,
        assignment,
        decision=decision,
        actor_kind="employer",
        actor_id=actor_id,
        now=now,
        settings=settings,
    )


async def get_work_day(
    session: TransactionSession, *, actor_id: uuid.UUID, work_day_id: uuid.UUID
) -> dict[str, Any]:
    day = await session.scalar(select(WorkDay).where(WorkDay.id == work_day_id))
    if day is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == day.assignment_id)
    )
    if assignment is None or actor_id not in {assignment.employer_id, assignment.worker_id}:
        raise NotFound()
    view = work_day_view(day)
    check = (
        await session.execute(
            select(ArrivalCheck)
            .where(ArrivalCheck.work_day_id == day.id)
            .order_by(ArrivalCheck.captured_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if check is not None:
        view["arrival_check"] = {
            "distance_m": check.distance_m,
            "within_radius": check.within_radius,
            "captured_at": check.captured_at.isoformat(),
        }
    finish_request = (
        await session.execute(
            select(WorkFinishRequest)
            .where(WorkFinishRequest.work_day_id == day.id)
            .order_by(WorkFinishRequest.requested_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if finish_request is not None:
        view["early_finish_request"] = finish_request_view(finish_request)
    return view


__all__ = [
    "approve",
    "arrive",
    "confirm_arrival",
    "create_proposal",
    "finish",
    "finish_request_view",
    "get_work_day",
    "mark_absent",
    "no_show_decision",
    "proposal_view",
    "report_no_show",
    "request_early_finish",
    "respond_early_finish",
    "respond_proposal",
    "work_day_view",
]
