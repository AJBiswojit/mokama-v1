"""SQL for job requests, booking assignments and reservations (Prompt 12).

No business rules live here. Every function joins the caller's
``TransactionSession`` and nothing commits.

Lock order (see :mod:`app.modules.requests.service` for the binding contract)::

    users -> user_roles -> worker_profiles        (worker chain)
    users -> user_roles -> employer_profiles      (employer chain)
    jobs -> job_requests -> booking_assignments -> booking_reservations
    -> job_interest_events / honour rows -> scheduled_actions (fence last)
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import Select, and_, false, func, or_, select

from app.core.uow import TransactionSession
from app.db.models.identity import WorkerProfile
from app.db.models.jobs import (
    BookingAssignment,
    BookingReservation,
    Job,
    JobInterest,
    JobRequest,
)
from app.db.models.trust_ops import UserBlock

# --- request reads -----------------------------------------------------------


async def lock_request(session: TransactionSession, request_id: uuid.UUID) -> JobRequest | None:
    """Lock one request row (after the job row — never before it)."""
    return cast(
        JobRequest | None,
        await session.scalar(
            select(JobRequest).where(JobRequest.id == request_id).with_for_update()
        ),
    )


async def request(session: TransactionSession, request_id: uuid.UUID) -> JobRequest | None:
    return cast(
        JobRequest | None,
        await session.scalar(select(JobRequest).where(JobRequest.id == request_id)),
    )


async def request_pair(
    session: TransactionSession, *, job_id: uuid.UUID, worker_id: uuid.UUID
) -> JobRequest | None:
    """The durable ``(job, worker)`` relationship, whatever its status.

    ``UNIQUE (job_id, worker_id)`` makes this a single row even historically, so a
    terminal request is never silently reopened (D-12-02).
    """
    return cast(
        JobRequest | None,
        await session.scalar(
            select(JobRequest).where(JobRequest.job_id == job_id, JobRequest.worker_id == worker_id)
        ),
    )


async def pending_request_for_job(
    session: TransactionSession, job_id: uuid.UUID
) -> JobRequest | None:
    """The single outstanding offer for a listing (partial unique index backs it)."""
    return cast(
        JobRequest | None,
        await session.scalar(
            select(JobRequest).where(JobRequest.job_id == job_id, JobRequest.status == "PENDING")
        ),
    )


async def add_request(session: TransactionSession, request: JobRequest) -> None:
    session.raw.add(request)


async def add_assignment(session: TransactionSession, assignment: BookingAssignment) -> None:
    session.raw.add(assignment)


async def add_reservation(session: TransactionSession, reservation: BookingReservation) -> None:
    session.raw.add(reservation)


# --- overlap / conflict probes ----------------------------------------------


async def worker_overlap_exists(
    session: TransactionSession,
    *,
    worker_id: uuid.UUID,
    slots: list[tuple[dt.datetime, dt.datetime]],
    exclude_job_id: uuid.UUID | None = None,
) -> bool:
    """Whether an active reservation overlaps any offered shift slot.

    Advisory only: the authoritative guarantee is the GiST exclusion constraint
    ``worker_active_slot_no_overlap``. This probe makes the common case a friendly
    409 before the insert instead of a translated integrity error, and the
    constraint still decides under concurrency.
    """
    if not slots:
        return False
    overlapping = or_(
        false(),
        *[
            BookingReservation.slot.overlaps(func.tstzrange(start, end, "[)"))
            for start, end in slots
        ],
    )
    statement = (
        select(BookingReservation.id)
        .join(BookingAssignment, BookingAssignment.id == BookingReservation.assignment_id)
        .where(
            BookingReservation.worker_id == worker_id,
            BookingReservation.active.is_(True),
            overlapping,
        )
    )
    if exclude_job_id is not None:
        statement = statement.where(BookingAssignment.job_id != exclude_job_id)
    return bool(await session.scalar(statement.limit(1)))


async def active_assignment_for_job(
    session: TransactionSession, job_id: uuid.UUID
) -> BookingAssignment | None:
    """The one occupying assignment, if any (DB partial unique index backs it)."""
    return cast(
        BookingAssignment | None,
        await session.scalar(select(BookingAssignment).where(BookingAssignment.job_id == job_id)),
    )


async def pending_requests_between(
    session: TransactionSession,
    *,
    first_user_id: uuid.UUID,
    second_user_id: uuid.UUID,
) -> list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]]:
    """PENDING requests between the pair in either direction.

    Returns ``(job_id, request_id, employer_id, worker_id)`` rows in the
    deterministic ``(job_id, request_id)`` order the block-termination lock
    sequence relies on. Unlocked scan only — callers re-lock and revalidate.
    """
    result = await session.execute(
        select(
            JobRequest.job_id,
            JobRequest.id,
            JobRequest.employer_id,
            JobRequest.worker_id,
        )
        .where(
            JobRequest.status == "PENDING",
            or_(
                and_(
                    JobRequest.employer_id == first_user_id,
                    JobRequest.worker_id == second_user_id,
                ),
                and_(
                    JobRequest.employer_id == second_user_id,
                    JobRequest.worker_id == first_user_id,
                ),
            ),
        )
        .order_by(JobRequest.job_id, JobRequest.id)
    )
    return [(row[0], row[1], row[2], row[3]) for row in result.all()]


async def lock_worker_profile(
    session: TransactionSession, user_id: uuid.UUID
) -> WorkerProfile | None:
    """Lock the worker profile row alone (no eligibility assertions).

    Block termination refreshes response statistics for a worker-blocker
    without the acting-worker eligibility chain ``reject`` requires; the
    lock itself is what serializes against a simultaneous acceptance.
    """
    return cast(
        WorkerProfile | None,
        await session.scalar(
            select(WorkerProfile).where(WorkerProfile.user_id == user_id).with_for_update()
        ),
    )


async def blocked_between(
    session: TransactionSession,
    *,
    first_user_id: uuid.UUID,
    second_user_id: uuid.UUID,
) -> bool:
    """Whether an active block exists in either direction (Part M6)."""
    return bool(
        await session.scalar(
            select(UserBlock.id)
            .where(
                UserBlock.unblocked_at.is_(None),
                or_(
                    and_(
                        UserBlock.blocker_user_id == first_user_id,
                        UserBlock.subject_user_id == second_user_id,
                    ),
                    and_(
                        UserBlock.blocker_user_id == second_user_id,
                        UserBlock.subject_user_id == first_user_id,
                    ),
                ),
            )
            .limit(1)
        )
    )


async def worker_has_trade(
    session: TransactionSession, *, worker_profile_id: uuid.UUID, trade_id: uuid.UUID
) -> bool:
    """Whether the worker currently offers the job's trade."""
    from app.db.models.identity import WorkerTrade

    return bool(
        await session.scalar(
            select(WorkerTrade.id)
            .where(WorkerTrade.worker_id == worker_profile_id, WorkerTrade.trade_id == trade_id)
            .limit(1)
        )
    )


async def worker_profile(session: TransactionSession, user_id: uuid.UUID) -> WorkerProfile | None:
    return cast(
        WorkerProfile | None,
        await session.scalar(select(WorkerProfile).where(WorkerProfile.user_id == user_id)),
    )


# --- payment readiness ------------------------------------------------------


async def verified_payout_account_exists(
    session: TransactionSession, *, user_id: uuid.UUID, provider: str
) -> bool:
    """Whether the worker's provider payout account is verified (Part M1).

    Only consulted for offered ESCROW; RECORD_ONLY moves no money through the
    provider and therefore never requires KYC (``payout_required_before_accept``).
    """
    from app.db.models.payments import PaymentAccount

    return bool(
        await session.scalar(
            select(PaymentAccount.id)
            .where(
                PaymentAccount.user_id == user_id,
                PaymentAccount.provider == provider,
                PaymentAccount.kyc_status == "verified",
            )
            .limit(1)
        )
    )


# --- assignment / work rows -------------------------------------------------


async def job_assignments(
    session: TransactionSession, job_id: uuid.UUID
) -> list[BookingAssignment]:
    """Every assignment for a listing, newest acceptance first (history kept)."""
    return list(
        (
            await session.execute(
                select(BookingAssignment)
                .where(BookingAssignment.job_id == job_id)
                .order_by(BookingAssignment.accepted_at.desc(), BookingAssignment.id)
            )
        ).scalars()
    )


async def assignment_for_request(
    session: TransactionSession, *, job_id: uuid.UUID, worker_id: uuid.UUID
) -> BookingAssignment | None:
    """The assignment created by this participant pair, if any."""
    return cast(
        BookingAssignment | None,
        await session.scalar(
            select(BookingAssignment)
            .where(
                BookingAssignment.job_id == job_id,
                BookingAssignment.worker_id == worker_id,
            )
            .order_by(BookingAssignment.accepted_at.desc())
            .limit(1)
        ),
    )


async def add_work_day(session: TransactionSession, row: Any) -> None:
    session.raw.add(row)


# --- interest integration ---------------------------------------------------


async def lock_interest(
    session: TransactionSession, *, job_id: uuid.UUID, worker_id: uuid.UUID
) -> JobInterest | None:
    """Lock the participant's interest row (after job and request rows)."""
    return cast(
        JobInterest | None,
        await session.scalar(
            select(JobInterest)
            .where(JobInterest.job_id == job_id, JobInterest.worker_id == worker_id)
            .with_for_update()
        ),
    )


async def add_interest_event(session: TransactionSession, event: Any) -> None:
    session.raw.add(event)


# --- listing ----------------------------------------------------------------


def _listing_statement(
    *,
    worker_id: uuid.UUID | None,
    employer_id: uuid.UUID | None,
    statuses: tuple[str, ...] | None,
    before: tuple[dt.datetime, uuid.UUID] | None,
) -> Select[Any]:
    statement: Select[Any] = select(JobRequest, Job).join(Job, Job.id == JobRequest.job_id)
    if worker_id is not None:
        statement = statement.where(JobRequest.worker_id == worker_id)
    if employer_id is not None:
        statement = statement.where(JobRequest.employer_id == employer_id)
    if statuses:
        statement = statement.where(JobRequest.status.in_(statuses))
    if before is not None:
        sent_at, row_id = before
        statement = statement.where(
            (JobRequest.sent_at < sent_at)
            | ((JobRequest.sent_at == sent_at) & (JobRequest.id < row_id))
        )
    return statement.order_by(JobRequest.sent_at.desc(), JobRequest.id.desc())


async def list_requests(
    session: TransactionSession,
    *,
    worker_id: uuid.UUID | None = None,
    employer_id: uuid.UUID | None = None,
    statuses: tuple[str, ...] | None = None,
    before: tuple[dt.datetime, uuid.UUID] | None = None,
    limit: int = 21,
) -> list[tuple[JobRequest, Job]]:
    """One participant's requests, newest first, keyset-paginated."""
    statement = _listing_statement(
        worker_id=worker_id, employer_id=employer_id, statuses=statuses, before=before
    )
    rows = (await session.execute(statement.limit(limit))).all()
    return [(row[0], row[1]) for row in rows]


# --- response statistics (D-12-09) -----------------------------------------


async def answered_response_average(
    session: TransactionSession, *, worker_id: uuid.UUID
) -> tuple[int | None, int]:
    """Lifetime mean of ``response_seconds`` over answered requests.

    Qualifying rows are exactly the ones the service writes: ``responded_at`` and
    ``response_seconds`` set by an acceptance or a rejection. Unanswered
    expiries, employer withdrawals and terminal rows without a measurement are
    excluded by construction, so no fabricated timeout observation can enter.
    Returns ``(average_or_None, sample_count)``.
    """
    row = (
        await session.execute(
            select(
                func.avg(JobRequest.response_seconds),
                func.count(JobRequest.id),
            ).where(
                JobRequest.worker_id == worker_id,
                JobRequest.responded_at.is_not(None),
                JobRequest.response_seconds.is_not(None),
                JobRequest.response_seconds >= 0,
            )
        )
    ).one()
    average, count = row[0], int(row[1] or 0)
    if average is None or count == 0:
        return None, 0
    return round(float(average)), count


async def set_worker_response_stats(
    session: TransactionSession, *, worker_profile_id: uuid.UUID, average: int | None
) -> None:
    """Persist the recomputed average on the worker profile (Prompt 11 input).

    ``no_responses`` is deliberately untouched: Part M6 keeps it as an
    informational diagnostic and removes it from the reliability denominator, so
    rejection, silence and expiry never become an indirect penalty.
    """
    profile = await session.scalar(
        select(WorkerProfile).where(WorkerProfile.id == worker_profile_id).with_for_update()
    )
    if profile is not None:
        profile.avg_response_seconds = average


# --- commitment probes used by job cancellation -----------------------------


async def pending_requests(session: TransactionSession, job_id: uuid.UUID) -> list[JobRequest]:
    return list(
        (
            await session.execute(
                select(JobRequest)
                .where(JobRequest.job_id == job_id, JobRequest.status == "PENDING")
                .with_for_update()
            )
        ).scalars()
    )


async def request_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(select(JobRequest.id).where(JobRequest.job_id == job_id).limit(1))
    )


async def any_assignment_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(BookingAssignment.id).where(BookingAssignment.job_id == job_id).limit(1)
        )
    )


async def live_assignment_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Whether an assignment that has not reached a terminal state exists.

    Mirrors the ``uq_booking_assignments_active_job`` partial unique index:
    terminal assignments (completed/cancelled/expired — e.g. the original
    worker after a Prompt 15 no-show reopen) no longer block a replacement
    solicitation for the job's remaining dates.
    """
    return bool(
        await session.scalar(
            select(BookingAssignment.id)
            .where(
                BookingAssignment.job_id == job_id,
                BookingAssignment.status.in_(
                    ("accepted_awaiting_funding", "booked", "in_progress")
                ),
            )
            .limit(1)
        )
    )


__all__ = [
    "active_assignment_for_job",
    "add_assignment",
    "add_interest_event",
    "add_request",
    "add_reservation",
    "add_work_day",
    "answered_response_average",
    "any_assignment_exists",
    "assignment_for_request",
    "blocked_between",
    "job_assignments",
    "list_requests",
    "live_assignment_exists",
    "lock_interest",
    "lock_request",
    "pending_request_for_job",
    "pending_requests",
    "request",
    "request_exists",
    "request_pair",
    "set_worker_response_stats",
    "verified_payout_account_exists",
    "worker_has_trade",
    "worker_overlap_exists",
    "worker_profile",
]
