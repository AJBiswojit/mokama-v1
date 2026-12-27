"""Row-lock helpers for Prompt 15 daily execution.

Lock order is the binding Part M order — job → assignment → request → work
unit → tranche → operation → dispute — so every caller acquires rows in the
same sequence and concurrent HTTP/scheduler work cannot deadlock against
itself. Peek-then-lock (read the parent id unlocked, then lock the chain in
order) mirrors :func:`app.modules.payments.funding.lock_assignment`.
"""

from __future__ import annotations

import uuid
from typing import cast

from sqlalchemy import select

from app.core.errors import Forbidden, NotFound
from app.core.uow import TransactionSession
from app.db.models.identity import User, UserRoleAssignment
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.work import HourlySession, WageProposal, WorkDay, WorkFinishRequest


async def lock_work_chain(
    session: TransactionSession, work_day_id: uuid.UUID
) -> tuple[Job, BookingAssignment, WorkDay]:
    """Lock job → assignment → work day for one daily unit."""
    peek = (
        await session.execute(
            select(WorkDay.job_id, WorkDay.assignment_id).where(WorkDay.id == work_day_id)
        )
    ).one_or_none()
    if peek is None:
        raise NotFound()
    job = await session.scalar(select(Job).where(Job.id == peek.job_id).with_for_update())
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(BookingAssignment.id == peek.assignment_id)
        .with_for_update()
    )
    day = await session.scalar(select(WorkDay).where(WorkDay.id == work_day_id).with_for_update())
    if job is None or assignment is None or day is None:
        raise NotFound()
    return job, assignment, day


async def lock_hourly_chain(
    session: TransactionSession, session_id: uuid.UUID, *, for_update: bool = True
) -> tuple[Job, BookingAssignment, HourlySession]:
    """Lock job -> assignment -> hourly session for one hourly unit.

    ``for_update=False`` is the read-only variant used by the party view: a GET
    must never take row locks, otherwise concurrent readers serialize behind
    each other and a dashboard refresh can block a live clock-out (D-17).
    """
    peek = (
        await session.execute(
            select(HourlySession.job_id, HourlySession.assignment_id).where(
                HourlySession.id == session_id
            )
        )
    ).one_or_none()
    if peek is None:
        raise NotFound()
    job_stmt = select(Job).where(Job.id == peek.job_id)
    assignment_stmt = select(BookingAssignment).where(BookingAssignment.id == peek.assignment_id)
    hourly_stmt = select(HourlySession).where(HourlySession.id == session_id)
    if for_update:
        job_stmt = job_stmt.with_for_update()
        assignment_stmt = assignment_stmt.with_for_update()
        hourly_stmt = hourly_stmt.with_for_update()
    job = await session.scalar(job_stmt)
    assignment = await session.scalar(assignment_stmt)
    hourly = await session.scalar(hourly_stmt)
    if job is None or assignment is None or hourly is None:
        raise NotFound()
    return job, assignment, hourly


async def lock_proposal_chain(
    session: TransactionSession, proposal_id: uuid.UUID
) -> tuple[Job, BookingAssignment, WorkDay, WageProposal]:
    """Lock job → assignment → work day → wage proposal for one proposal."""
    peek = (
        await session.execute(
            select(WageProposal.work_day_id, WageProposal.assignment_id).where(
                WageProposal.id == proposal_id
            )
        )
    ).one_or_none()
    if peek is None or peek.work_day_id is None:
        # Hourly-session proposals belong to Prompt 16; they are not reachable
        # through the daily work API.
        raise NotFound()
    job, assignment, day = await lock_work_chain(session, peek.work_day_id)
    proposal = await session.scalar(
        select(WageProposal).where(WageProposal.id == proposal_id).with_for_update()
    )
    if proposal is None or proposal.assignment_id != assignment.id:
        raise NotFound()
    return job, assignment, day, proposal


async def lock_finish_request_chain(
    session: TransactionSession, request_id: uuid.UUID
) -> tuple[Job, BookingAssignment, WorkDay, WorkFinishRequest]:
    """Lock job → assignment → work day → mutual early-finish request."""
    peek = (
        await session.execute(
            select(WorkFinishRequest.work_day_id, WorkFinishRequest.assignment_id).where(
                WorkFinishRequest.id == request_id
            )
        )
    ).one_or_none()
    if peek is None:
        raise NotFound()
    job, assignment, day = await lock_work_chain(session, peek.work_day_id)
    request = await session.scalar(
        select(WorkFinishRequest).where(WorkFinishRequest.id == request_id).with_for_update()
    )
    if request is None or request.assignment_id != assignment.id:
        raise NotFound()
    return job, assignment, day, request


async def lock_actor_role(session: TransactionSession, user_id: uuid.UUID, role: str) -> User:
    """Lock the actor's user + role rows and require an active role.

    Suspended-account users cannot authenticate at all (Prompt 04), so the
    account checks here are defence in depth. A suspended or missing role
    stops *new work* (arrival, finish, approvals, decisions) while leaving
    restricted wage/evidence access to the owning modules (Part M C17).
    """
    user = cast(
        User | None,
        await session.scalar(select(User).where(User.id == user_id).with_for_update()),
    )
    if (
        user is None
        or user.deleted_at is not None
        or user.status in {"suspended", "deleted", "rejected"}
    ):
        raise Forbidden(details={"reason": "account_unavailable", "role": role})
    assignment = await session.scalar(
        select(UserRoleAssignment)
        .where(UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == role)
        .with_for_update()
    )
    if assignment is None:
        raise Forbidden(details={"reason": "role_not_assigned", "role": role})
    if assignment.role_status != "active":
        raise Forbidden(details={"reason": "role_suspended", "role": role})
    return user
