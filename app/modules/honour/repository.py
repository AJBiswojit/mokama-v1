"""SQL access for the Honour engine. No business rules here."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.uow import TransactionSession
from app.db.models.disputes import Dispute
from app.db.models.identity import EmployerProfile, User, UserRoleAssignment, WorkerProfile
from app.db.models.jobs import BookingAssignment, JobRequest
from app.db.models.trust_ops import HonourAppeal, HonourEvent, OutboxEvent
from app.db.models.work import HourlySession, WorkDay

PROFILE_MODELS: dict[str, type[WorkerProfile] | type[EmployerProfile]] = {
    "worker": WorkerProfile,
    "employer": EmployerProfile,
}


async def account(session: TransactionSession, user_id: uuid.UUID) -> User | None:
    return cast(User | None, await session.scalar(select(User).where(User.id == user_id)))


async def role_assignment(
    session: TransactionSession, user_id: uuid.UUID, role: str
) -> UserRoleAssignment | None:
    return cast(
        UserRoleAssignment | None,
        await session.scalar(
            select(UserRoleAssignment).where(
                UserRoleAssignment.user_id == user_id, UserRoleAssignment.role == role
            )
        ),
    )


async def profile_for_update(
    session: TransactionSession, user_id: uuid.UUID, role: str
) -> WorkerProfile | EmployerProfile | None:
    """Lock the authoritative score row first (documented honour lock order)."""
    model = PROFILE_MODELS[role]
    result = await session.lock_row(select(model).where(model.user_id == user_id))
    return cast(WorkerProfile | EmployerProfile | None, result.scalars().first())


async def event_by_key(session: TransactionSession, key: str) -> HonourEvent | None:
    return cast(
        HonourEvent | None,
        await session.scalar(select(HonourEvent).where(HonourEvent.idempotency_key == key)),
    )


async def event_by_id(session: TransactionSession, event_id: uuid.UUID) -> HonourEvent | None:
    return cast(
        HonourEvent | None,
        await session.scalar(select(HonourEvent).where(HonourEvent.id == event_id)),
    )


async def next_sequence(session: TransactionSession, user_id: uuid.UUID, role: str) -> int:
    current = await session.scalar(
        select(func.coalesce(func.max(HonourEvent.sequence_no), 0)).where(
            HonourEvent.user_id == user_id, HonourEvent.role == role
        )
    )
    return int(current or 0) + 1


async def rewarded_fast_accepts(
    session: TransactionSession,
    user_id: uuid.UUID,
    day_start: dt.datetime,
    day_end: dt.datetime,
) -> int:
    """Rewarded fast-acceptance events for one worker inside one local day."""
    count = await session.scalar(
        select(func.count())
        .select_from(HonourEvent)
        .where(
            HonourEvent.user_id == user_id,
            HonourEvent.role == "worker",
            HonourEvent.event_type == "fast_accept",
            HonourEvent.delta != 0,
            HonourEvent.created_at >= day_start,
            HonourEvent.created_at < day_end,
        )
    )
    return int(count or 0)


def add_event(session: TransactionSession, event: HonourEvent) -> None:
    session.raw.add(event)


async def update_profile(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    role: str,
    score: int,
    label: str,
    counter: str | None,
    counter_delta: int,
) -> None:
    """Persist the new score/label and, when applicable, one counter step."""
    model = PROFILE_MODELS[role]
    values: dict[str, Any] = {"honour_score": score, "honour_label": label}
    if counter is not None and counter_delta != 0:
        column = getattr(model, counter)
        await session.execute(
            update(model)
            .where(model.user_id == user_id)
            .values(**values, **{counter: func.greatest(column + counter_delta, 0)})
        )
    else:
        await session.execute(update(model).where(model.user_id == user_id).values(**values))


# --- authoritative business rows (evidence cross-checks) --------------------


async def job_request(session: TransactionSession, request_id: uuid.UUID) -> JobRequest | None:
    return cast(
        JobRequest | None,
        await session.scalar(select(JobRequest).where(JobRequest.id == request_id)),
    )


async def booking_assignment(
    session: TransactionSession, assignment_id: uuid.UUID
) -> BookingAssignment | None:
    return cast(
        BookingAssignment | None,
        await session.scalar(
            select(BookingAssignment).where(BookingAssignment.id == assignment_id)
        ),
    )


async def work_day(session: TransactionSession, work_day_id: uuid.UUID) -> WorkDay | None:
    return cast(
        WorkDay | None, await session.scalar(select(WorkDay).where(WorkDay.id == work_day_id))
    )


async def hourly_session(
    session: TransactionSession, session_id: uuid.UUID
) -> HourlySession | None:
    return cast(
        HourlySession | None,
        await session.scalar(select(HourlySession).where(HourlySession.id == session_id)),
    )


async def dispute(session: TransactionSession, dispute_id: uuid.UUID) -> Dispute | None:
    return cast(
        Dispute | None, await session.scalar(select(Dispute).where(Dispute.id == dispute_id))
    )


# --- appeals ----------------------------------------------------------------


async def appeal_by_id(
    session: TransactionSession, appeal_id: uuid.UUID, *, lock: bool = False
) -> HonourAppeal | None:
    statement = select(HonourAppeal).where(HonourAppeal.id == appeal_id)
    if lock:
        result = await session.lock_row(statement)
        return cast(HonourAppeal | None, result.scalars().first())
    return cast(HonourAppeal | None, await session.scalar(statement))


async def appeal_for_event(
    session: TransactionSession, event_id: uuid.UUID, *, lock: bool = False
) -> HonourAppeal | None:
    statement = select(HonourAppeal).where(HonourAppeal.honour_event_id == event_id)
    if lock:
        result = await session.lock_row(statement)
        return cast(HonourAppeal | None, result.scalars().first())
    return cast(HonourAppeal | None, await session.scalar(statement))


def add_appeal(session: TransactionSession, appeal: HonourAppeal) -> None:
    session.raw.add(appeal)


# --- history ----------------------------------------------------------------


async def history_page(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    role: str | None,
    before: tuple[dt.datetime, uuid.UUID] | None,
    limit: int,
) -> list[HonourEvent]:
    statement = select(HonourEvent).where(HonourEvent.user_id == user_id)
    if role is not None:
        statement = statement.where(HonourEvent.role == role)
    if before is not None:
        created_at, row_id = before
        statement = statement.where(
            or_(
                HonourEvent.created_at < created_at,
                (HonourEvent.created_at == created_at) & (HonourEvent.id < row_id),
            )
        )
    statement = statement.order_by(HonourEvent.created_at.desc(), HonourEvent.id.desc()).limit(
        limit
    )
    return list((await session.execute(statement)).scalars().all())


async def appeal_states(
    session: TransactionSession, event_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    if not event_ids:
        return {}
    rows = (
        (
            await session.execute(
                select(HonourAppeal).where(HonourAppeal.honour_event_id.in_(event_ids))
            )
        )
        .scalars()
        .all()
    )
    return {
        row.honour_event_id: {"id": row.id, "state": row.state, "decision_at": row.decision_at}
        for row in rows
    }


async def assignment_jobs(
    session: TransactionSession, assignment_ids: list[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    if not assignment_ids:
        return {}
    rows = (
        await session.execute(
            select(BookingAssignment.id, BookingAssignment.job_id).where(
                BookingAssignment.id.in_(assignment_ids)
            )
        )
    ).all()
    return {row[0]: row[1] for row in rows}


async def profile_summaries(
    session: TransactionSession, user_id: uuid.UUID
) -> dict[str, dict[str, Any]]:
    summaries: dict[str, dict[str, Any]] = {}
    for role, model in PROFILE_MODELS.items():
        row = await session.scalar(select(model).where(model.user_id == user_id))
        if row is None:
            continue
        counters = {"jobs_completed": int(row.jobs_completed)}
        if isinstance(row, WorkerProfile):
            counters["no_shows"] = int(row.no_shows)
            counters["no_responses"] = int(row.no_responses)
        else:
            counters["late_fundings"] = int(row.late_fundings)
        summaries[role] = {
            "score": int(row.honour_score),
            "label": str(row.honour_label),
            "counters": counters,
        }
    return summaries


# --- durable intents --------------------------------------------------------


def add_outbox(session: TransactionSession, event: OutboxEvent) -> None:
    session.raw.add(event)


async def add_outbox_unique(session: TransactionSession, event: OutboxEvent) -> bool:
    """Insert a dedupe-keyed outbox intent; False when this identity exists."""
    result = await session.execute(
        pg_insert(OutboxEvent)
        .values(
            id=event.id,
            event_key=event.event_key,
            event_type=event.event_type,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            payload=event.payload,
            status="pending",
            next_attempt_at=event.next_attempt_at,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        .returning(OutboxEvent.id)
    )
    return result.scalar_one_or_none() is not None


# --- verification -----------------------------------------------------------


async def verification_targets(
    session: TransactionSession, *, limit: int
) -> list[tuple[uuid.UUID, str]]:
    rows = (
        await session.execute(
            select(HonourEvent.user_id, HonourEvent.role)
            .distinct()
            .order_by(HonourEvent.user_id, HonourEvent.role)
            .limit(limit)
        )
    ).all()
    targets: dict[tuple[uuid.UUID, str], None] = {(row[0], row[1]): None for row in rows}
    # Profiles without any events are the missing-genesis baseline: they must
    # be counted honestly instead of being fabricated into findings.
    for role, model in PROFILE_MODELS.items():
        if len(targets) >= limit:
            break
        profile_rows = (
            await session.execute(select(model.user_id).order_by(model.user_id).limit(limit))
        ).all()
        for (user_id,) in profile_rows:
            targets.setdefault((user_id, role), None)
    return list(targets)[:limit]


async def chain_rows(
    session: TransactionSession, user_id: uuid.UUID, role: str
) -> list[HonourEvent]:
    return list(
        (
            await session.execute(
                select(HonourEvent)
                .where(HonourEvent.user_id == user_id, HonourEvent.role == role)
                .order_by(HonourEvent.sequence_no)
            )
        )
        .scalars()
        .all()
    )


async def duplicate_reversals(
    session: TransactionSession,
) -> list[tuple[uuid.UUID, int]]:
    rows = (
        await session.execute(
            select(HonourEvent.reverses_event_id, func.count())
            .where(HonourEvent.reverses_event_id.is_not(None))
            .group_by(HonourEvent.reverses_event_id)
            .having(func.count() > 1)
        )
    ).all()
    return [(row[0], int(row[1])) for row in rows]


async def appeals_page(
    session: TransactionSession,
    *,
    state: str | None,
    before: tuple[dt.datetime, uuid.UUID] | None,
    limit: int,
) -> list[HonourAppeal]:
    statement = select(HonourAppeal)
    if state is not None:
        statement = statement.where(HonourAppeal.state == state)
    if before is not None:
        created_at, row_id = before
        statement = statement.where(
            or_(
                HonourAppeal.created_at < created_at,
                (HonourAppeal.created_at == created_at) & (HonourAppeal.id < row_id),
            )
        )
    statement = statement.order_by(HonourAppeal.created_at.desc(), HonourAppeal.id.desc()).limit(
        limit
    )
    return list((await session.execute(statement)).scalars().all())
