"""SQL for job management. No business rules live here.

Every function joins the caller's ``TransactionSession``; nothing commits.
Row locks are explicit and taken in the documented order
(``users -> user_roles -> employer_profiles -> jobs -> job_requests ->
booking_assignments -> booking_reservations -> escrow_tranches ->
job_status_events -> scheduled_actions``).
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import Select, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.uow import TransactionSession
from app.db.models.identity import EmployerProfile, User, UserRoleAssignment
from app.db.models.jobs import (
    BookingAssignment,
    BookingReservation,
    Job,
    JobRequest,
    JobStatusEvent,
)
from app.db.models.payments import EscrowTranche
from app.db.models.reference import Block, District, State, Trade

#: Statuses that count as an existing commitment to a worker or to money.
COMMITTED_JOB_STATUSES: tuple[str, ...] = (
    "REQUEST_PENDING",
    "ACCEPTED_AWAITING_FUNDING",
    "BOOKED",
    "IN_PROGRESS",
    "COMPLETED",
    "DISPUTED",
)
#: Assignment statuses that represent a live or historical employment record.
LIVE_ASSIGNMENT_STATUSES: tuple[str, ...] = (
    "accepted_awaiting_funding",
    "booked",
    "in_progress",
    "completed",
)


# --- authority ---------------------------------------------------------------


async def lock_user(session: TransactionSession, user_id: uuid.UUID) -> User | None:
    """Lock the account row; account state must not change under a mutation."""
    return cast(
        User | None,
        await session.scalar(select(User).where(User.id == user_id).with_for_update()),
    )


async def lock_employer_role(
    session: TransactionSession, user_id: uuid.UUID
) -> UserRoleAssignment | None:
    """Lock the employer role row so a concurrent suspension is serialized."""
    return cast(
        UserRoleAssignment | None,
        await session.scalar(
            select(UserRoleAssignment)
            .where(UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == "employer")
            .with_for_update()
        ),
    )


async def lock_employer_profile(
    session: TransactionSession, user_id: uuid.UUID
) -> EmployerProfile | None:
    return cast(
        EmployerProfile | None,
        await session.scalar(
            select(EmployerProfile).where(EmployerProfile.user_id == user_id).with_for_update()
        ),
    )


async def employer_role_status(session: TransactionSession, user_id: uuid.UUID) -> str | None:
    return cast(
        str | None,
        await session.scalar(
            select(UserRoleAssignment.role_status).where(
                UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == "employer"
            )
        ),
    )


# --- reference data ----------------------------------------------------------


async def active_trade(session: TransactionSession, trade_id: uuid.UUID) -> Trade | None:
    return cast(
        Trade | None,
        await session.scalar(select(Trade).where(Trade.id == trade_id, Trade.is_active.is_(True))),
    )


async def location_chain(
    session: TransactionSession,
    *,
    state_id: uuid.UUID,
    district_id: uuid.UUID,
    block_id: uuid.UUID,
) -> tuple[State, District, Block] | None:
    """Resolve the full active hierarchy and verify each parent relationship."""
    state = (
        await session.execute(select(State).where(State.id == state_id, State.is_active.is_(True)))
    ).scalar_one_or_none()
    district = (
        await session.execute(
            select(District).where(
                District.id == district_id,
                District.state_id == state_id,
                District.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    block = (
        await session.execute(
            select(Block).where(
                Block.id == block_id,
                Block.district_id == district_id,
                Block.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if state is None or district is None or block is None:
        return None
    return state, district, block


# --- job code ----------------------------------------------------------------


async def next_job_code(session: TransactionSession, *, ist_year: int) -> str:
    """Allocate ``JOB-YYYY-NNNNNN`` from the durable database sequence.

    The sequence is global and monotonic and is *never* reset at a year
    boundary; the year is display context only. Values past six digits render in
    full — ``jobs.code`` is ``String(32)`` and the format below never truncates.
    A rolled-back transaction may leave a gap: identifiers are unique, not
    gapless.
    """
    value = await session.scalar(text("SELECT nextval('public.jobs_code_seq')"))
    number = int(value)
    if number < 1:  # defensive: the sequence is monotonic from 1
        raise RuntimeError("jobs_code_seq returned a non-positive value")
    return f"JOB-{ist_year:04d}-{number:06d}"


async def code_exists(session: TransactionSession, code: str) -> bool:
    return bool(await session.scalar(select(Job.id).where(Job.code == code)))


async def latest_consent(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    consent_type: str,
    role: str = "employer",
) -> Any:
    """The most recent role-scoped consent row for one notice type."""
    from app.db.models.identity import Consent

    return (
        await session.execute(
            select(Consent)
            .where(
                Consent.user_id == user_id,
                Consent.role == role,
                Consent.consent_type == consent_type,
            )
            .order_by(Consent.created_at.desc(), Consent.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def has_role(session: TransactionSession, *, user_id: uuid.UUID, role: str) -> bool:
    return bool(
        await session.scalar(
            select(UserRoleAssignment.id)
            .where(UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == role)
            .limit(1)
        )
    )


async def assigned_worker(session: TransactionSession, job_id: uuid.UUID) -> uuid.UUID | None:
    """The worker of the live assignment, if any (authoritative relationship)."""
    from sqlalchemy import or_

    return cast(
        uuid.UUID | None,
        await session.scalar(
            select(BookingAssignment.worker_id)
            .where(
                BookingAssignment.job_id == job_id,
                or_(
                    BookingAssignment.ended_at.is_(None),
                    BookingAssignment.status.in_(LIVE_ASSIGNMENT_STATUSES),
                ),
            )
            .order_by(BookingAssignment.accepted_at.desc())
            .limit(1)
        ),
    )


async def area_names(session: TransactionSession, *, job: Job) -> dict[str, str] | None:
    """Localized block/district/state names for area-level display only."""
    row = (
        await session.execute(
            select(Block.name_en, District.name_en, State.name_en)
            .join(District, District.id == Block.district_id)
            .join(State, State.id == District.state_id)
            .where(Block.id == job.block_id)
        )
    ).first()
    if row is None:
        return None
    return {"block": row[0], "district": row[1], "state": row[2]}


# --- job reads/writes --------------------------------------------------------


async def lock_job(session: TransactionSession, job_id: uuid.UUID) -> Job | None:
    return cast(
        Job | None,
        await session.scalar(select(Job).where(Job.id == job_id).with_for_update()),
    )


async def job(session: TransactionSession, job_id: uuid.UUID) -> Job | None:
    return cast(Job | None, await session.scalar(select(Job).where(Job.id == job_id)))


async def add_job(session: TransactionSession, job: Job) -> None:
    session.raw.add(job)


async def job_status_events(session: TransactionSession, job_id: uuid.UUID) -> list[JobStatusEvent]:
    return list(
        (
            await session.execute(
                select(JobStatusEvent)
                .where(JobStatusEvent.job_id == job_id)
                .order_by(JobStatusEvent.created_at, JobStatusEvent.id)
            )
        ).scalars()
    )


async def add_status_event(session: TransactionSession, event: JobStatusEvent) -> bool:
    """Insert one append-only history row; ``False`` if the identity exists.

    ``occurrence_key`` is the durable business identity. A replay resolves to the
    existing row (no second history row, no error) so an idempotent retry cannot
    manufacture history for a transition that already happened.
    """
    if event.occurrence_key is None:
        session.raw.add(event)
        await session.flush()
        return True
    result = await session.execute(
        pg_insert(JobStatusEvent)
        .values(
            # The ORM default is a server-side ``gen_random_uuid()``; a Core
            # INSERT bypasses it, so the identity is materialized here.
            id=event.id if event.id is not None else uuid.uuid4(),
            job_id=event.job_id,
            from_status=event.from_status,
            to_status=event.to_status,
            actor_type=event.actor_type,
            actor_id=event.actor_id,
            reason=event.reason,
            meta=event.meta,
            occurrence_key=event.occurrence_key,
            created_at=event.created_at,
        )
        .on_conflict_do_nothing(
            index_elements=[JobStatusEvent.occurrence_key],
            # The uniqueness is a partial index (legacy rows have no key), so
            # the inference must repeat its predicate exactly.
            index_where=JobStatusEvent.occurrence_key.is_not(None),
        )
        .returning(JobStatusEvent.id)
    )
    return result.scalar_one_or_none() is not None


# --- commitment probes -------------------------------------------------------


async def any_request_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Any request row, in any state. Used to refuse a term rewrite/erasure."""
    return bool(
        await session.scalar(select(JobRequest.id).where(JobRequest.job_id == job_id).limit(1))
    )


async def pending_request_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Whether the listing currently carries a *live* (``PENDING``) offer.

    Terminal requests are permanent history, not obligations: only a pending one
    may block closing the listing.
    """
    return bool(
        await session.scalar(
            select(JobRequest.id)
            .where(JobRequest.job_id == job_id, JobRequest.status == "PENDING")
            .limit(1)
        )
    )


async def live_assignment_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Any assignment row (live or historical) blocks a term rewrite/erasure."""
    return bool(
        await session.scalar(
            select(BookingAssignment.id).where(BookingAssignment.job_id == job_id).limit(1)
        )
    )


async def active_reservation_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(BookingReservation.id)
            .join(BookingAssignment, BookingAssignment.id == BookingReservation.assignment_id)
            .where(
                BookingAssignment.job_id == job_id,
                BookingReservation.active.is_(True),
            )
            .limit(1)
        )
    )


async def tranche_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Any escrow tranche (funded or not) means money is involved.

    ``escrow_tranches`` has no ``job_id`` column: money is attached to a work
    unit, which is attached to an assignment, which belongs to the job. The join
    is deliberate - a job that never reached an assignment cannot have money.
    """
    return bool(
        await session.scalar(
            select(EscrowTranche.id)
            .join(BookingAssignment, BookingAssignment.id == EscrowTranche.assignment_id)
            .where(BookingAssignment.job_id == job_id)
            .limit(1)
        )
    )


async def work_record_exists(session: TransactionSession, job_id: uuid.UUID) -> bool:
    """Earned or recorded work is never discarded by a Prompt 10 cancellation."""
    from sqlalchemy import exists

    from app.db.models.work import HourlySession, WorkDay

    work_day = exists().where(WorkDay.job_id == job_id)
    hourly = exists().where(HourlySession.job_id == job_id)
    return bool(await session.scalar(select(work_day | hourly)))


# --- listing -----------------------------------------------------------------


async def employer_jobs(
    session: TransactionSession,
    *,
    employer_id: uuid.UUID,
    statuses: tuple[str, ...] | None,
    before: tuple[dt.datetime, uuid.UUID] | None,
    limit: int,
) -> list[Job]:
    """One employer's jobs, newest first, keyset-paginated on (created_at, id)."""
    statement: Select[Any] = select(Job).where(Job.employer_id == employer_id)
    if statuses:
        statement = statement.where(Job.status.in_(statuses))
    if before is not None:
        created_at, row_id = before
        statement = statement.where(
            (Job.created_at < created_at) | ((Job.created_at == created_at) & (Job.id < row_id))
        )
    statement = statement.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit)
    return list((await session.execute(statement)).scalars())


# --- timers ------------------------------------------------------------------


async def expiry_action_run_at(
    session: TransactionSession, job_id: uuid.UUID, action_type: str
) -> dt.datetime | None:
    """Current pending expiry deadline, if any (never trusts a cached value)."""
    from app.db.models.trust_ops import ScheduledAction

    return cast(
        dt.datetime | None,
        await session.scalar(
            select(ScheduledAction.run_at)
            .where(
                ScheduledAction.action_type == action_type,
                ScheduledAction.entity_id == job_id,
                ScheduledAction.status == "pending",
            )
            .order_by(ScheduledAction.generation.desc())
            .limit(1)
        ),
    )


__all__ = [
    "COMMITTED_JOB_STATUSES",
    "LIVE_ASSIGNMENT_STATUSES",
    "active_reservation_exists",
    "active_trade",
    "add_job",
    "add_status_event",
    "any_request_exists",
    "area_names",
    "assigned_worker",
    "code_exists",
    "employer_jobs",
    "employer_role_status",
    "expiry_action_run_at",
    "has_role",
    "job",
    "job_status_events",
    "latest_consent",
    "live_assignment_exists",
    "location_chain",
    "lock_employer_profile",
    "lock_employer_role",
    "lock_job",
    "lock_user",
    "next_job_code",
    "pending_request_exists",
    "tranche_exists",
    "work_record_exists",
]
