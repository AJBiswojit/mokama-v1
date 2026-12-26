"""Prompt 08 Honour Score engine coverage on real PostgreSQL.

Every test drives the engine against real transactions: durable identities,
row locks, counters, outbox intents and the verification handler. Nothing here
mocks persistence; settings are the only stub, and they mirror the registry.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute
from app.db.models.enums import HonourEventType
from app.db.models.identity import (
    AdminUser,
    EmployerProfile,
    User,
    UserRoleAssignment,
    WorkerProfile,
)
from app.db.models.jobs import BookingAssignment, Job, JobRequest
from app.db.models.reference import Block, District, State, Trade
from app.db.models.trust_ops import AuditLog, HonourEvent, OutboxEvent
from app.db.models.work import WorkDay
from app.modules.honour import service as honour_service
from app.modules.honour import verify as honour_verify
from app.modules.honour.events import label_for
from app.modules.reference.settings_registry import REGISTRY
from sqlalchemy import select, update

pytestmark = pytest.mark.integration


class StubSettings:
    """Registry-backed settings reader (the engine's SettingsReader contract)."""

    def __init__(self, **overrides: Any) -> None:
        self.values: dict[str, Any] = {
            definition.key: definition.default for definition in REGISTRY
        }
        self.values.update(overrides)

    async def get(self, key: str) -> Any:
        return self.values[key]


DEFAULTS = StubSettings()


async def add_user(
    sessions: Any,
    user_id: uuid.UUID,
    *,
    roles: tuple[str, ...] = ("worker",),
    score: int = 50,
) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+916{(int.from_bytes(user_id.bytes[:4], 'big') % 10**9):09d}",
                phone_verified_at=dt.datetime(2026, 12, 9, tzinfo=dt.UTC),
                language="en",
            )
        )
        await uow.session.flush()
        for role in roles:
            uow.session.raw.add(UserRoleAssignment(user_id=user_id, role=role))
            if role == "worker":
                uow.session.raw.add(
                    WorkerProfile(
                        user_id=user_id, honour_score=score, honour_label=label_for(score)
                    )
                )
            else:
                uow.session.raw.add(
                    EmployerProfile(
                        user_id=user_id, honour_score=score, honour_label=label_for(score)
                    )
                )


async def add_admin(
    sessions: Any, admin_id: uuid.UUID, *, linked_user_id: uuid.UUID | None = None
) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            AdminUser(
                id=admin_id,
                email=f"{admin_id}@example.test",
                full_name="Honour Admin",
                role="moderator",
                password_hash="x" * 60,
                totp_enabled=True,
                review_identity_attested=True,
                linked_user_id=linked_user_id,
                status="active",
            )
        )


async def add_job(sessions: Any, *, job_id: uuid.UUID, employer_id: uuid.UUID) -> None:
    """Create the authoritative Job row (plus reference rows) behind a fixture."""
    async with UnitOfWork(sessions) as uow:
        existing = (
            await uow.session.execute(select(Job).where(Job.id == job_id))
        ).scalar_one_or_none()
        if existing is not None:
            return
        account = (
            await uow.session.execute(select(User).where(User.id == employer_id))
        ).scalar_one_or_none()
        if account is None:
            uow.session.raw.add(
                User(
                    id=employer_id,
                    phone_e164=f"+917{(int.from_bytes(employer_id.bytes[:4], 'big') % 10**9):09d}",
                    phone_verified_at=dt.datetime(2026, 12, 9, tzinfo=dt.UTC),
                    language="en",
                )
            )
            uow.session.raw.add(UserRoleAssignment(user_id=employer_id, role="employer"))
            await uow.session.flush()
        profile = (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == employer_id)
            )
        ).scalar_one_or_none()
        if profile is None:
            profile = EmployerProfile(user_id=employer_id)
            uow.session.raw.add(profile)
            await uow.session.flush()
        trade = Trade(slug=f"trade-{job_id.hex[:12]}", name_en="Integration Trade")
        state = State(code=job_id.hex[:4].upper(), name_en="Integration State")
        uow.session.raw.add_all([trade, state])
        await uow.session.flush()
        district = District(state_id=state.id, name_en="Integration District")
        uow.session.raw.add(district)
        await uow.session.flush()
        block = Block(district_id=district.id, name_en="Integration Block")
        uow.session.raw.add(block)
        await uow.session.flush()
        uow.session.raw.add(
            Job(
                id=job_id,
                code=f"JOB{job_id.hex[:20]}",
                employer_id=employer_id,
                employer_profile_id=profile.id,
                title="Integration job",
                description="Integration job description",
                trade_id=trade.id,
                job_type="per_day",
                start_date=(NOW + dt.timedelta(days=1)).date(),
                end_date=(NOW + dt.timedelta(days=2)).date(),
                start_time=dt.time(9, 0),
                shift_end_time=dt.time(17, 0),
                wage_per_day_paise=10_000,
                state_id=state.id,
                district_id=district.id,
                block_id=block.id,
                address_text="Integration address",
            )
        )


async def add_request(
    sessions: Any,
    *,
    request_id: uuid.UUID,
    job_id: uuid.UUID,
    worker_id: uuid.UUID,
    employer_id: uuid.UUID,
    sent_at: dt.datetime,
    status: str,
) -> None:
    await add_job(sessions, job_id=job_id, employer_id=employer_id)
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            JobRequest(
                id=request_id,
                job_id=job_id,
                worker_id=worker_id,
                employer_id=employer_id,
                sent_at=sent_at,
                expires_at=sent_at + dt.timedelta(hours=6),
                status=status,
                source="employer_search",
            )
        )


async def add_assignment(
    sessions: Any,
    *,
    assignment_id: uuid.UUID,
    job_id: uuid.UUID,
    worker_id: uuid.UUID,
    employer_id: uuid.UUID,
    accepted_at: dt.datetime,
    payment_mode: str = "RECORD_ONLY",
    status: str = "booked",
    booking_deadline: dt.datetime | None = None,
) -> None:
    await add_job(sessions, job_id=job_id, employer_id=employer_id)
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            BookingAssignment(
                id=assignment_id,
                job_id=job_id,
                employer_id=employer_id,
                worker_id=worker_id,
                payment_mode=payment_mode,
                provider="mock" if payment_mode == "ESCROW" else None,
                terms_snapshot={"v": 1},
                accepted_at=accepted_at,
                booking_deadline=booking_deadline or (accepted_at + dt.timedelta(hours=2)),
                status=status,
            )
        )


async def add_workday(
    sessions: Any,
    *,
    day_id: uuid.UUID,
    assignment_id: uuid.UUID,
    job_id: uuid.UUID,
    start: dt.datetime,
    end: dt.datetime,
) -> None:
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            WorkDay(
                id=day_id,
                assignment_id=assignment_id,
                job_id=job_id,
                work_date=start.date(),
                scheduled_start_at=start,
                scheduled_end_at=end,
                agreed_wage_paise=10_000,
                status="SCHEDULED",
            )
        )


async def add_dispute(
    sessions: Any,
    *,
    dispute_id: uuid.UUID,
    job_id: uuid.UUID,
    raised_by: uuid.UUID,
    against_user_id: uuid.UUID,
    decision: str | None = None,
    frivolous_flag: bool = False,
) -> None:
    async with UnitOfWork(sessions) as uow:
        row = Dispute(
            id=dispute_id,
            kind="FINANCIAL",
            scope_type="job",
            job_id=job_id,
            raised_by=raised_by,
            raised_by_role="worker",
            against_user_id=against_user_id,
            category="non_payment",
            description="integration fixture dispute",
            status="OPEN",
            frivolous_flag=frivolous_flag,
        )
        if decision is not None:
            row.decision = decision
            row.decided_at = dt.datetime(2026, 12, 10, tzinfo=dt.UTC)
            row.status = "RESOLVED"
            if decision == "SPLIT":
                row.split_worker_pct = 50
        uow.session.raw.add(row)


async def profile_row(sessions: Any, user_id: uuid.UUID, role: str) -> Any:
    async with UnitOfWork(sessions) as uow:
        if role == "worker":
            return (
                await uow.session.execute(
                    select(WorkerProfile).where(WorkerProfile.user_id == user_id)
                )
            ).scalar_one()
        return (
            await uow.session.execute(
                select(EmployerProfile).where(EmployerProfile.user_id == user_id)
            )
        ).scalar_one()


async def event_rows(sessions: Any, user_id: uuid.UUID) -> list[HonourEvent]:
    async with UnitOfWork(sessions) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(HonourEvent)
                    .where(HonourEvent.user_id == user_id)
                    .order_by(HonourEvent.sequence_no)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)
    raise AssertionError("unreachable")


async def outbox_keys(sessions: Any) -> list[str]:
    async with UnitOfWork(sessions) as uow:
        rows = (await uow.session.execute(select(OutboxEvent))).scalars().all()
        return [row.event_key for row in rows]
    raise AssertionError("unreachable")


async def apply(
    sessions: Any,
    *,
    user_id: uuid.UUID,
    role: str,
    event_type: HonourEventType,
    scope_type: str,
    scope_id: str,
    reason: str = "integration fixture",
    now: dt.datetime,
    settings: StubSettings = DEFAULTS,
    evidence: dict[str, Any] | None = None,
    actor_type: str = "system",
    actor_id: uuid.UUID | None = None,
    author_delta: int | None = None,
) -> honour_service.AppliedEvent:
    async with UnitOfWork(sessions) as uow:
        result = await honour_service.apply_event(
            uow.session,
            user_id=user_id,
            role=role,
            event_type=event_type,
            scope_type=scope_type,
            scope_id=scope_id,
            reason=reason,
            actor_type=actor_type,
            actor_id=actor_id,
            now=now,
            settings=settings,
            evidence=evidence,
            author_delta=author_delta,
        )
    return result


NOW = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.UTC)


async def test_completed_work_rewards_worker_and_counts(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=3),
        status="completed",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "completed_at": (NOW - dt.timedelta(hours=1)).isoformat(),
            "payment_confirmed": True,
            "payment_mode": "RECORD_ONLY",
            "external_payment_confirmed": True,
        },
    )
    assert (applied.requested_delta, applied.effective_delta) == (5, 5)
    assert (applied.score_before, applied.score_after) == (50, 55)
    assert applied.sequence_no == 1 and not applied.duplicate
    profile = await profile_row(sessionmaker, worker, "worker")
    assert (int(profile.honour_score), profile.jobs_completed) == (55, 1)
    assert profile.honour_label == "Average"
    rows = await event_rows(sessionmaker, worker)
    assert len(rows) == 1
    assert rows[0].assignment_id == assignment
    assert rows[0].idempotency_key == f"completed_work:assignment:{assignment}:{worker}:worker"
    assert rows[0].actor_type == "system"
    keys = await outbox_keys(sessionmaker)
    assert keys == [f"honour.score_changed:{rows[0].idempotency_key}"]


async def test_employer_completed_work_is_counter_only(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=3),
        status="completed",
    )
    applied = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "completed_at": (NOW - dt.timedelta(hours=1)).isoformat(),
            "payment_confirmed": True,
            "payment_mode": "RECORD_ONLY",
            "external_payment_confirmed": True,
        },
    )
    assert (applied.requested_delta, applied.effective_delta) == (0, 0)
    profile = await profile_row(sessionmaker, employer, "employer")
    assert (int(profile.honour_score), profile.jobs_completed) == (50, 1)
    assert await outbox_keys(sessionmaker) == []


async def test_clamp_at_upper_bound_records_effective_delta(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, score=98)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=3),
        status="completed",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "completed_at": NOW.isoformat(),
            "payment_confirmed": True,
            "payment_mode": "RECORD_ONLY",
            "external_payment_confirmed": True,
        },
    )
    assert applied.requested_delta == 5
    assert applied.effective_delta == 2
    assert (applied.score_before, applied.score_after) == (98, 100)
    row = (await event_rows(sessionmaker, worker))[0]
    assert (int(row.delta), int(row.effective_delta)) == (5, 2)


async def test_replay_is_idempotent_and_conflicts_reject(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker = uuid.uuid4()
    request_id, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_request(
        sessionmaker,
        request_id=request_id,
        job_id=job,
        worker_id=worker,
        employer_id=uuid.uuid4(),
        sent_at=NOW - dt.timedelta(days=1),
        status="EXPIRED",
    )
    evidence = {"request_id": str(request_id)}
    first = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.NO_RESPONSE,
        scope_type="request",
        scope_id=str(request_id),
        reason="expired unanswered",
        now=NOW,
        evidence=evidence,
    )
    replay = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.NO_RESPONSE,
        scope_type="request",
        scope_id=str(request_id),
        reason="expired unanswered",
        now=NOW + dt.timedelta(days=400),
        settings=StubSettings(HONOUR_NO_RESPONSE_DELTA=0),
        evidence=evidence,
    )
    assert replay.duplicate and replay.id == first.id
    assert (replay.score_before, replay.score_after) == (first.score_before, first.score_after)
    assert len(await event_rows(sessionmaker, worker)) == 1
    with pytest.raises(Conflict):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.NO_RESPONSE,
            scope_type="request",
            scope_id=str(request_id),
            reason="a different story",
            now=NOW,
            evidence=evidence,
        )


async def test_fairness_zero_weights_are_unfailable(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker = uuid.uuid4()
    request_id, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_request(
        sessionmaker,
        request_id=request_id,
        job_id=job,
        worker_id=worker,
        employer_id=uuid.uuid4(),
        sent_at=NOW - dt.timedelta(days=1),
        status="EXPIRED",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.NO_RESPONSE,
        scope_type="request",
        scope_id=str(request_id),
        now=NOW,
        settings=StubSettings(HONOUR_NO_RESPONSE_DELTA=9),
        evidence={"request_id": str(request_id)},
    )
    assert (applied.requested_delta, applied.effective_delta) == (0, 0)
    profile = await profile_row(sessionmaker, worker, "worker")
    assert (int(profile.honour_score), profile.no_responses) == (50, 1)
    assert await outbox_keys(sessionmaker) == []


async def test_rejected_request_carries_no_penalty(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker = uuid.uuid4()
    request_id, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_request(
        sessionmaker,
        request_id=request_id,
        job_id=job,
        worker_id=worker,
        employer_id=uuid.uuid4(),
        sent_at=NOW - dt.timedelta(days=1),
        status="REJECTED",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.REJECTED_REQUEST,
        scope_type="request",
        scope_id=str(request_id),
        now=NOW,
        settings=StubSettings(HONOUR_REJECTED_REQUEST_DELTA=-9),
        evidence={"request_id": str(request_id)},
    )
    assert applied.effective_delta == 0
    assert (await profile_row(sessionmaker, worker, "worker")).no_responses == 0


async def test_fast_accept_window_boundary_and_reward(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    request_id, assignment, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    sent = NOW - dt.timedelta(minutes=10)
    await add_request(
        sessionmaker,
        request_id=request_id,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        sent_at=sent,
        status="ACCEPTED",
    )
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=sent + dt.timedelta(minutes=4, seconds=59),
        status="booked",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.FAST_ACCEPT,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "request_id": str(request_id),
            "booking_confirmed": True,
            "payment_mode": "RECORD_ONLY",
        },
    )
    assert (applied.requested_delta, applied.effective_delta) == (2, 2)

    # Six minutes after the request: the fast-accept event is not eligible.
    late_request, late_assignment, late_job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await add_request(
        sessionmaker,
        request_id=late_request,
        job_id=late_job,
        worker_id=worker,
        employer_id=employer,
        sent_at=sent,
        status="ACCEPTED",
    )
    await add_assignment(
        sessionmaker,
        assignment_id=late_assignment,
        job_id=late_job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=sent + dt.timedelta(minutes=6),
        status="booked",
    )
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(late_assignment),
            now=NOW,
            evidence={
                "assignment_id": str(late_assignment),
                "request_id": str(late_request),
                "booking_confirmed": True,
                "payment_mode": "RECORD_ONLY",
            },
        )


async def test_fast_accept_daily_cap_records_zero_reward_and_resets(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    base = NOW
    results = []
    for _ in range(2):
        request_id, assignment, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        sent = base - dt.timedelta(minutes=10)
        await add_request(
            sessionmaker,
            request_id=request_id,
            job_id=job,
            worker_id=worker,
            employer_id=employer,
            sent_at=sent,
            status="ACCEPTED",
        )
        await add_assignment(
            sessionmaker,
            assignment_id=assignment,
            job_id=job,
            worker_id=worker,
            employer_id=employer,
            accepted_at=sent + dt.timedelta(minutes=1),
            status="booked",
        )
        results.append(
            await apply(
                sessionmaker,
                user_id=worker,
                role="worker",
                event_type=HonourEventType.FAST_ACCEPT,
                scope_type="assignment",
                scope_id=str(assignment),
                now=base,
                evidence={
                    "assignment_id": str(assignment),
                    "request_id": str(request_id),
                    "booking_confirmed": True,
                    "payment_mode": "RECORD_ONLY",
                },
            )
        )
    assert (results[0].requested_delta, results[1].requested_delta) == (2, 0)
    assert results[1].duplicate is False and results[1].sequence_no == 2
    assert (await profile_row(sessionmaker, worker, "worker")).honour_score == 52

    # Next IST day the reward becomes available again.
    request_id, assignment, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tomorrow = base + dt.timedelta(days=1)
    sent = tomorrow - dt.timedelta(minutes=10)
    await add_request(
        sessionmaker,
        request_id=request_id,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        sent_at=sent,
        status="ACCEPTED",
    )
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=sent + dt.timedelta(minutes=1),
        status="booked",
    )
    third = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.FAST_ACCEPT,
        scope_type="assignment",
        scope_id=str(assignment),
        now=tomorrow,
        evidence={
            "assignment_id": str(assignment),
            "request_id": str(request_id),
            "booking_confirmed": True,
            "payment_mode": "RECORD_ONLY",
        },
    )
    assert third.requested_delta == 2


async def test_fast_accept_daily_cap_is_atomic_under_contention(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    attempts = []
    for _ in range(2):
        request_id, assignment, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        sent = NOW - dt.timedelta(minutes=10)
        await add_request(
            sessionmaker,
            request_id=request_id,
            job_id=job,
            worker_id=worker,
            employer_id=employer,
            sent_at=sent,
            status="ACCEPTED",
        )
        await add_assignment(
            sessionmaker,
            assignment_id=assignment,
            job_id=job,
            worker_id=worker,
            employer_id=employer,
            accepted_at=sent + dt.timedelta(minutes=1),
            status="booked",
        )
        attempts.append((request_id, assignment))

    async def reward(request_id: uuid.UUID, assignment: uuid.UUID) -> int:
        applied = await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.FAST_ACCEPT,
            scope_type="assignment",
            scope_id=str(assignment),
            now=NOW,
            evidence={
                "assignment_id": str(assignment),
                "request_id": str(request_id),
                "booking_confirmed": True,
                "payment_mode": "RECORD_ONLY",
            },
        )
        return applied.requested_delta

    deltas = await asyncio.gather(*(reward(*attempt) for attempt in attempts))
    assert sorted(deltas) == [0, 2], "daily reward must be granted exactly once under contention"
    assert (await profile_row(sessionmaker, worker, "worker")).honour_score == 52


async def test_worker_no_show_rules_counters_and_exemptions(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job, day_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(days=1),
    )
    start = NOW - dt.timedelta(hours=2)
    await add_workday(
        sessionmaker,
        day_id=day_id,
        assignment_id=assignment,
        job_id=job,
        start=start,
        end=start + dt.timedelta(hours=8),
    )
    evidence = {
        "work_day_id": str(day_id),
        "no_fault_exception": False,
        "arrival_recorded": False,
    }
    # Cutoff is min(start + 4h, end) = start + 4h; two hours in is too early.
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.WORKER_NO_SHOW,
            scope_type="work_day",
            scope_id=str(day_id),
            now=NOW,
            evidence=evidence,
        )

    later = start + dt.timedelta(hours=5)
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_NO_SHOW,
        scope_type="work_day",
        scope_id=str(day_id),
        now=later,
        evidence=evidence,
    )
    assert (applied.requested_delta, applied.effective_delta) == (-8, -8)
    profile = await profile_row(sessionmaker, worker, "worker")
    assert (int(profile.honour_score), profile.no_shows) == (42, 1)

    # No-fault exception and recorded arrival are never penalised.
    exempt_day, arrived_day = uuid.uuid4(), uuid.uuid4()
    await add_workday(
        sessionmaker,
        day_id=exempt_day,
        assignment_id=assignment,
        job_id=job,
        start=start + dt.timedelta(days=1),
        end=start + dt.timedelta(days=1, hours=8),
    )
    await add_workday(
        sessionmaker,
        day_id=arrived_day,
        assignment_id=assignment,
        job_id=job,
        start=start + dt.timedelta(days=2),
        end=start + dt.timedelta(days=2, hours=8),
    )
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.WORKER_NO_SHOW,
            scope_type="work_day",
            scope_id=str(exempt_day),
            now=later,
            evidence={
                "work_day_id": str(exempt_day),
                "no_fault_exception": True,
                "arrival_recorded": False,
            },
        )
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.WORKER_NO_SHOW,
            scope_type="work_day",
            scope_id=str(arrived_day),
            now=later,
            evidence={
                "work_day_id": str(arrived_day),
                "no_fault_exception": False,
                "arrival_recorded": True,
            },
        )


async def test_worker_cancel_penalty(sessionmaker: Any, truncate_tables: None) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=2),
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_CANCEL,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "cancelled_at": NOW.isoformat(),
        },
    )
    assert applied.requested_delta == -6
    profile = await profile_row(sessionmaker, worker, "worker")
    assert int(profile.honour_score) == 44


async def test_employer_on_time_record_only_and_escrow(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=5),
        status="completed",
    )
    applied = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.EMPLOYER_ON_TIME,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "payment_mode": "RECORD_ONLY",
            "approval_on_time": True,
            "payment_on_time": True,
        },
    )
    assert applied.requested_delta == 3

    # RECORD_ONLY must not fail for lacking escrow funding.
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=employer,
            role="employer",
            event_type=HonourEventType.EMPLOYER_ON_TIME,
            scope_type="assignment",
            scope_id=str(uuid.uuid4()),
            now=NOW,
            evidence={
                "assignment_id": str(assignment),
                "payment_mode": "RECORD_ONLY",
                "funding_on_time": False,
                "approval_on_time": True,
                "payment_on_time": True,
            },
        )


async def test_funding_missed_dedupe_and_obligation_gate(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=5),
        payment_mode="ESCROW",
        booking_deadline=NOW - dt.timedelta(hours=1),
    )
    evidence = {"assignment_id": str(assignment)}
    first = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.FUNDING_MISSED,
        scope_type="funding_obligation",
        scope_id=str(assignment),
        now=NOW,
        evidence=evidence,
    )
    assert first.requested_delta == -2
    replay = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.FUNDING_MISSED,
        scope_type="funding_obligation",
        scope_id=str(assignment),
        now=NOW + dt.timedelta(days=300),
        evidence=evidence,
    )
    assert replay.duplicate and replay.id == first.id
    profile = await profile_row(sessionmaker, employer, "employer")
    assert (int(profile.honour_score), profile.late_fundings) == (48, 1)

    # A RECORD_ONLY assignment carries no funding obligation.
    other, other_job = uuid.uuid4(), uuid.uuid4()
    await add_assignment(
        sessionmaker,
        assignment_id=other,
        job_id=other_job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=5),
        booking_deadline=NOW - dt.timedelta(hours=1),
    )
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=employer,
            role="employer",
            event_type=HonourEventType.FUNDING_MISSED,
            scope_type="funding_obligation",
            scope_id=str(other),
            now=NOW,
            evidence={"assignment_id": str(other)},
        )


async def test_employer_late_cancel_window(sessionmaker: Any, truncate_tables: None) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=30),
    )
    # Twelve hours or more before start is not a late cancellation for Honour.
    # Use the same scope as the evidence so the boundary itself is evaluated.
    for seconds in (12 * 3600, 12 * 3600 + 1):
        with pytest.raises(ValidationFailed) as exc:
            await apply(
                sessionmaker,
                user_id=employer,
                role="employer",
                event_type=HonourEventType.EMPLOYER_LATE_CANCEL,
                scope_type="assignment",
                scope_id=str(assignment),
                now=NOW,
                evidence={
                    "assignment_id": str(assignment),
                    "cancelled_at": NOW.isoformat(),
                    "shift_start_at": (NOW + dt.timedelta(seconds=seconds)).isoformat(),
                },
            )
        assert exc.value.details["reason"] == "cancellation_not_late"

    shift_start = NOW + dt.timedelta(hours=6)
    applied = await apply(
        sessionmaker,
        user_id=employer,
        role="employer",
        event_type=HonourEventType.EMPLOYER_LATE_CANCEL,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "cancelled_at": NOW.isoformat(),
            "shift_start_at": shift_start.isoformat(),
        },
    )
    assert applied.requested_delta == applied.effective_delta == -3


async def test_dispute_event_matrix(sessionmaker: Any, truncate_tables: None) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    job = uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_job(sessionmaker, job_id=job, employer_id=employer)

    raised = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=raised,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_RAISED,
        scope_type="dispute",
        scope_id=str(raised),
        now=NOW,
        settings=StubSettings(HONOUR_DISPUTE_RAISED_DELTA=-5),
        evidence={"dispute_id": str(raised)},
    )
    assert applied.effective_delta == 0, "raising a dispute is never penalised"

    lost = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=lost,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
        decision="FAVOUR_EMPLOYER",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_LOST,
        scope_type="dispute",
        scope_id=str(lost),
        now=NOW,
        evidence={"dispute_id": str(lost), "fault_attributed_to": str(worker)},
    )
    assert applied.requested_delta == -5
    # Losing without explicit fault attribution is rejected.
    other_lost = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=other_lost,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
        decision="FAVOUR_EMPLOYER",
    )
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.DISPUTE_LOST,
            scope_type="dispute",
            scope_id=str(other_lost),
            now=NOW,
            evidence={"dispute_id": str(other_lost), "fault_attributed_to": str(employer)},
        )

    won = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=won,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
        decision="FAVOUR_WORKER",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_WON,
        scope_type="dispute",
        scope_id=str(won),
        now=NOW,
        evidence={"dispute_id": str(won), "fault_attributed_to": str(employer)},
    )
    assert applied.requested_delta == 2

    neutral = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=neutral,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
        decision="NEUTRAL",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_NEUTRAL,
        scope_type="dispute",
        scope_id=str(neutral),
        now=NOW,
        evidence={"dispute_id": str(neutral), "outcome": "NEUTRAL"},
    )
    assert applied.effective_delta == 0

    frivolous = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=frivolous,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
        decision="FAVOUR_EMPLOYER",
        frivolous_flag=True,
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.DISPUTE_FRIVOLOUS,
        scope_type="dispute",
        scope_id=str(frivolous),
        now=NOW,
        evidence={
            "dispute_id": str(frivolous),
            "frivolous_finding": True,
            "finding_note": "explicit supported frivolous finding on file",
        },
    )
    assert applied.requested_delta == -3
    # Losing alone never makes a dispute frivolous.
    no_flag = uuid.uuid4()
    await add_dispute(
        sessionmaker,
        dispute_id=no_flag,
        job_id=job,
        raised_by=worker,
        against_user_id=employer,
        decision="FAVOUR_EMPLOYER",
    )
    with pytest.raises(ValidationFailed):
        await apply(
            sessionmaker,
            user_id=worker,
            role="worker",
            event_type=HonourEventType.DISPUTE_FRIVOLOUS,
            scope_type="dispute",
            scope_id=str(no_flag),
            now=NOW,
            evidence={
                "dispute_id": str(no_flag),
                "frivolous_finding": True,
                "finding_note": "claimant lost the dispute",
            },
        )


async def test_admin_adjust_bounds_audit_and_no_counters(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, admin_id = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker)
    await add_admin(sessionmaker, admin_id)
    actor = honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4())

    async def adjust(
        delta: int, operation_ref: str, *, reason: str = "documented exception"
    ) -> Any:
        async with UnitOfWork(sessionmaker) as uow:
            result = await honour_service.admin_adjust(
                uow.session,
                admin=actor,
                user_id=worker,
                role="worker",
                delta=delta,
                reason=reason,
                operation_ref=operation_ref,
                now=NOW,
                settings=DEFAULTS,
            )
        return result

    applied = await adjust(5, "op_adjust01")
    assert (applied.requested_delta, applied.effective_delta) == (5, 5)
    profile = await profile_row(sessionmaker, worker, "worker")
    assert int(profile.honour_score) == 55
    # Counters stay untouched by administrative adjustments.
    assert (profile.jobs_completed, profile.no_shows, profile.no_responses) == (0, 0, 0)

    async with UnitOfWork(sessionmaker) as uow:
        logs = (
            (
                await uow.session.execute(
                    select(AuditLog).where(AuditLog.action == "honour.event_applied")
                )
            )
            .scalars()
            .all()
        )
        assert len(logs) == 1 and logs[0].actor_id == admin_id

    with pytest.raises(ValidationFailed):
        await adjust(0, "op_adjust02")
    with pytest.raises(ValidationFailed):
        await adjust(11, "op_adjust03")
    with pytest.raises(ValidationFailed):
        await adjust(-11, "op_adjust04")
    # The registry cap bounds the authorised delta too.
    with pytest.raises(ValidationFailed):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.admin_adjust(
                uow.session,
                admin=actor,
                user_id=worker,
                role="worker",
                delta=6,
                reason="over the tightened cap",
                operation_ref="op_adjust05",
                now=NOW,
                settings=StubSettings(HONOUR_ADMIN_ADJUST_MAX=5),
            )

    replay = await adjust(5, "op_adjust01")
    assert replay.duplicate and replay.requested_delta == 5
    with pytest.raises(Conflict):
        await adjust(-5, "op_adjust01")

    # Conflict of interest: an admin linked to the subject may not adjust.
    linked_admin = uuid.uuid4()
    await add_admin(sessionmaker, linked_admin, linked_user_id=worker)
    with pytest.raises(Forbidden):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.admin_adjust(
                uow.session,
                admin=honour_service.AdminActor(actor_id=linked_admin, session_id=uuid.uuid4()),
                user_id=worker,
                role="worker",
                delta=1,
                reason="self dealing attempt",
                operation_ref="op_adjust06",
                now=NOW,
                settings=DEFAULTS,
            )


async def _seed_penalised_worker(sessions: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Worker with an upheld no-show finding to appeal (50 -> 42, no_shows=1)."""
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job, day_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await add_user(sessions, worker)
    await add_user(sessions, employer, roles=("employer",))
    await add_assignment(
        sessions,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(days=1),
    )
    start = NOW - dt.timedelta(hours=10)
    await add_workday(
        sessions,
        day_id=day_id,
        assignment_id=assignment,
        job_id=job,
        start=start,
        end=start + dt.timedelta(hours=8),
    )
    await apply(
        sessions,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.WORKER_NO_SHOW,
        scope_type="work_day",
        scope_id=str(day_id),
        now=NOW,
        evidence={
            "work_day_id": str(day_id),
            "no_fault_exception": False,
            "arrival_recorded": False,
        },
    )
    events = await event_rows(sessions, worker)
    return worker, events[0].id, day_id


async def test_appeal_approve_correction_and_counter_rollback(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, event_id, _ = await _seed_penalised_worker(sessionmaker)
    admin_id = uuid.uuid4()
    await add_admin(sessionmaker, admin_id)
    actor = honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4())

    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=event_id, statement="I was present", now=NOW
        )
    assert submitted["state"] == "open"
    # Submission never moves the score and emits no message of its own.
    assert (await profile_row(sessionmaker, worker, "worker")).honour_score == 42
    keys_after_seed = await outbox_keys(sessionmaker)
    assert len(keys_after_seed) == 1 and keys_after_seed[0].startswith("honour.score_changed:")
    assert await outbox_keys(sessionmaker) == keys_after_seed

    # One review lifecycle per original event.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.submit_appeal(
                uow.session, user_id=worker, event_id=event_id, statement="again", now=NOW
            )

    async with UnitOfWork(sessionmaker) as uow:
        decision = await honour_service.decide_appeal(
            uow.session,
            admin=actor,
            appeal_id=uuid.UUID(submitted["id"]),
            decision="approve",
            reason="arrival evidence accepted",
            now=NOW,
            settings=DEFAULTS,
        )
    assert decision["state"] == "approved"
    correction = decision["correction"]
    assert correction is not None
    assert (correction["requested_delta"], correction["effective_delta"]) == (8, 8)
    profile = await profile_row(sessionmaker, worker, "worker")
    assert (int(profile.honour_score), profile.no_shows) == (50, 0)
    rows = await event_rows(sessionmaker, worker)
    assert len(rows) == 2
    assert rows[1].event_type == "correction"
    assert rows[1].reverses_event_id == rows[0].id
    keys = await outbox_keys(sessionmaker)
    assert f"honour.appeal_decided:{submitted['id']}" in keys, (
        "one decision message; the correction does not emit a separate score_changed"
    )
    assert len([key for key in keys if key.startswith("honour.appeal_decided:")]) == 1
    assert len([key for key in keys if key.startswith("honour.score_changed:")]) == 1, (
        "only the original finding's message; no score_changed for the correction"
    )

    # A finally decided appeal never reopens.
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.decide_appeal(
                uow.session,
                admin=actor,
                appeal_id=uuid.UUID(submitted["id"]),
                decision="reject",
                reason="changed my mind",
                now=NOW,
                settings=DEFAULTS,
            )


async def test_appeal_reject_preserves_score(sessionmaker: Any, truncate_tables: None) -> None:
    worker, event_id, _ = await _seed_penalised_worker(sessionmaker)
    admin_id = uuid.uuid4()
    await add_admin(sessionmaker, admin_id)
    actor = honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4())

    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=event_id, statement="appeal", now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        decision = await honour_service.decide_appeal(
            uow.session,
            admin=actor,
            appeal_id=uuid.UUID(submitted["id"]),
            decision="reject",
            reason="evidence does not overturn the finding",
            now=NOW,
            settings=DEFAULTS,
        )
    assert decision["state"] == "rejected" and decision["correction"] is None
    profile = await profile_row(sessionmaker, worker, "worker")
    assert (int(profile.honour_score), profile.no_shows) == (42, 1)
    keys = await outbox_keys(sessionmaker)
    assert f"honour.appeal_decided:{submitted['id']}" in keys


async def test_appeal_clamped_reversal_and_reversal_uniqueness(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, employer = uuid.uuid4(), uuid.uuid4()
    assignment, job = uuid.uuid4(), uuid.uuid4()
    await add_user(sessionmaker, worker, score=98)
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment,
        job_id=job,
        worker_id=worker,
        employer_id=employer,
        accepted_at=NOW - dt.timedelta(hours=3),
        status="completed",
    )
    applied = await apply(
        sessionmaker,
        user_id=worker,
        role="worker",
        event_type=HonourEventType.COMPLETED_WORK,
        scope_type="assignment",
        scope_id=str(assignment),
        now=NOW,
        evidence={
            "assignment_id": str(assignment),
            "completed_at": NOW.isoformat(),
            "payment_confirmed": True,
            "payment_mode": "RECORD_ONLY",
            "external_payment_confirmed": True,
        },
    )
    assert (applied.requested_delta, applied.effective_delta) == (5, 2)

    admin_id = uuid.uuid4()
    await add_admin(sessionmaker, admin_id)
    actor = honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        submitted = await honour_service.submit_appeal(
            uow.session, user_id=worker, event_id=applied.id, statement="double entry", now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        decision = await honour_service.decide_appeal(
            uow.session,
            admin=actor,
            appeal_id=uuid.UUID(submitted["id"]),
            decision="approve",
            reason="duplicate completion record",
            now=NOW,
            settings=DEFAULTS,
        )
    correction = decision["correction"]
    assert correction is not None
    # The reversal undoes the EFFECTIVE delta (+2), never the requested +5.
    assert correction["requested_delta"] == -2
    assert (correction["score_before"], correction["score_after"]) == (100, 98)

    rows = await event_rows(sessionmaker, worker)
    assert rows[-1].reverses_event_id == rows[0].id
    # Corrections are not appealable; the original is already reversed.
    with pytest.raises(ValidationFailed):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.submit_appeal(
                uow.session, user_id=worker, event_id=rows[-1].id, statement="re-reverse", now=NOW
            )
    with pytest.raises((ValidationFailed, Conflict)):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.apply_event(
                uow.session,
                user_id=worker,
                role="worker",
                event_type=HonourEventType.CORRECTION,
                scope_type="honour_event",
                scope_id=str(rows[0].id),
                reason="manual second reversal attempt",
                actor_type="admin",
                actor_id=admin_id,
                now=NOW,
                settings=DEFAULTS,
                evidence={"reverses_event_id": str(rows[0].id)},
            )


async def test_appeal_eligibility_and_ownership(sessionmaker: Any, truncate_tables: None) -> None:
    worker, event_id, _ = await _seed_penalised_worker(sessionmaker)
    stranger = uuid.uuid4()
    await add_user(sessionmaker, stranger)

    with pytest.raises(NotFound):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.submit_appeal(
                uow.session, user_id=stranger, event_id=event_id, statement="not mine", now=NOW
            )

    admin_id = uuid.uuid4()
    await add_admin(sessionmaker, admin_id, linked_user_id=worker)
    with pytest.raises(Forbidden):
        async with UnitOfWork(sessionmaker) as uow:
            submitted = await honour_service.submit_appeal(
                uow.session, user_id=worker, event_id=event_id, statement="appeal", now=NOW
            )
            await honour_service.decide_appeal(
                uow.session,
                admin=honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4()),
                appeal_id=uuid.UUID(submitted["id"]),
                decision="approve",
                reason="self review attempt",
                now=NOW,
                settings=DEFAULTS,
            )


async def test_history_allowlist_and_combined_role_pagination(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from app.core.pagination import CursorCodec, InvalidCursor

    user = uuid.uuid4()
    await add_user(sessionmaker, user, roles=("worker", "employer"))
    request_ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    for request_id in request_ids:
        await add_request(
            sessionmaker,
            request_id=request_id,
            job_id=uuid.uuid4(),
            worker_id=user,
            employer_id=uuid.uuid4(),
            sent_at=NOW - dt.timedelta(days=1),
            status="EXPIRED",
        )
        await apply(
            sessionmaker,
            user_id=user,
            role="worker",
            event_type=HonourEventType.NO_RESPONSE,
            scope_type="request",
            scope_id=str(request_id),
            now=NOW,
            evidence={"request_id": str(request_id)},
        )
    for index in range(2):
        admin_id = uuid.uuid4()
        await add_admin(sessionmaker, admin_id)
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.admin_adjust(
                uow.session,
                admin=honour_service.AdminActor(actor_id=admin_id, session_id=uuid.uuid4()),
                user_id=user,
                role="employer",
                delta=1,
                reason="history pagination fixture",
                operation_ref=f"hist_{index:06d}",
                now=NOW + dt.timedelta(minutes=10 + index),
                settings=DEFAULTS,
            )

    codec = CursorCodec("test-secret", ttl_seconds=3600)
    now = NOW + dt.timedelta(hours=1)

    # Combined-role paging is deterministic: no skips, no duplicates.
    seen: list[str] = []
    cursor: str | None = None
    first_cursor: str | None = None
    for _ in range(5):
        async with UnitOfWork(sessionmaker) as uow:
            page = await honour_service.history(
                uow.session,
                user_id=user,
                role=None,
                cursor_token=cursor,
                limit=2,
                codec=codec,
                now=now,
            )
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if first_cursor is None:
            first_cursor = cursor
        if not page["has_more"]:
            break
    assert len(seen) == 5 and len(set(seen)) == 5

    async with UnitOfWork(sessionmaker) as uow:
        page = await honour_service.history(
            uow.session,
            user_id=user,
            role="employer",
            cursor_token=None,
            limit=50,
            codec=codec,
            now=now,
        )
    assert len(page["items"]) == 2
    allowed = {
        "id",
        "event_type",
        "reason_code",
        "reason",
        "role",
        "requested_delta",
        "effective_delta",
        "score_before",
        "score_after",
        "sequence_no",
        "job_id",
        "assignment_id",
        "dispute_id",
        "reverses_event_id",
        "occurred_at",
        "appeal",
    }
    for item in page["items"]:
        assert item["role"] == "employer"
        assert set(item) <= allowed
        assert "evidence" not in item and "actor_id" not in item

    # A cursor is bound to the caller and the role context.
    other_user = uuid.uuid4()
    await add_user(sessionmaker, other_user, roles=("worker", "employer"))
    with pytest.raises(InvalidCursor):
        async with UnitOfWork(sessionmaker) as uow:
            await honour_service.history(
                uow.session,
                user_id=other_user,
                role="employer",
                cursor_token=first_cursor,
                limit=2,
                codec=codec,
                now=now,
            )


async def test_verify_detects_tampering_without_repair(
    sessionmaker: Any, truncate_tables: None
) -> None:
    worker, _, _ = await _seed_penalised_worker(sessionmaker)

    report = await honour_verify.run_verification(sessionmaker, now=NOW)
    assert report.discrepancies == [], "consistent state produces no false alerts"

    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            update(WorkerProfile)
            .where(WorkerProfile.user_id == worker)
            .values(honour_score=99, honour_label="Excellent")
        )

    report = await honour_verify.run_verification(sessionmaker, now=NOW)
    kinds = {finding.kind for finding in report.discrepancies}
    assert "profile_mismatch" in kinds
    assert report.new_alerts == 1

    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
        assert int(profile.honour_score) == 99, "verification never repairs"
        logs = (
            (
                await uow.session.execute(
                    select(AuditLog).where(AuditLog.action == "honour.verify_mismatch")
                )
            )
            .scalars()
            .all()
        )
        assert len(logs) == 1

    repeat = await honour_verify.run_verification(sessionmaker, now=NOW + dt.timedelta(hours=1))
    assert repeat.new_alerts == 0 and repeat.suppressed_alerts >= 1
