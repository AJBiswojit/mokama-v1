"""Shared fixtures and helpers for the Prompt 11 discovery/matching tests.

Everything runs on the real PostgreSQL test database with independent
sessions. Nothing here mocks a repository: the helpers only build rows the
production queries then read back.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any, cast

from app.core.uow import UnitOfWork
from app.db.models.identity import Consent, User, UserRoleAssignment, WorkerProfile, WorkerTrade
from app.db.models.jobs import (
    BookingAssignment,
    BookingReservation,
    Job,
    JobInterest,
    JobInterestEvent,
)
from app.db.models.trust_ops import HonourEvent
from app.modules.users.service import _NOTICES  # the notice versions the gate uses
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range


class StubSettings:
    """Dict-backed settings reader (per-test overrides, registry defaults)."""

    def __init__(self, base: Any = None, **overrides: Any) -> None:
        self.base = base
        self.overrides = overrides

    async def get(self, key: str) -> Any:
        if key in self.overrides:
            return self.overrides[key]
        if self.base is not None:
            return await self.base.get(key)
        from app.modules.reference.settings_registry import BY_KEY

        return BY_KEY[key].default

    def invalidate(self) -> None:
        if self.base is not None:
            self.base.invalidate()


async def make_worker_profile(
    sessions: Any,
    *,
    now: dt.datetime,
    refs: dict[str, uuid.UUID],
    honour_score: int = 50,
    jobs_completed: int = 0,
    experience_years: int = 3,
    avg_response_seconds: int | None = None,
    is_available: bool = True,
    available_updated_at: dt.datetime | None = None,
    pincode: str | None = "752100",
    district_id: uuid.UUID | None = None,
    block_id: uuid.UUID | None = None,
    profile_completeness: int = 100,
    consents: bool = True,
    role_status: str = "active",
    account_status: str = "active",
    adult: str = "self_declared",
    trade_id: uuid.UUID | None = None,
    add_trade: bool = True,
    full_name: str = "Synthetic Worker",
) -> uuid.UUID:
    """A fully eligible worker account (all Prompt 11 candidate gates pass)."""
    user_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+9196{uuid.uuid4().int % 10**8:08d}",
                phone_verified_at=now,
                language="en",
                status=account_status,
                adult_eligibility_status=adult,
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            UserRoleAssignment(user_id=user_id, role="worker", role_status=role_status)
        )
        uow.session.raw.add(
            WorkerProfile(
                id=profile_id,
                user_id=user_id,
                full_name=full_name,
                state_id=refs["state"],
                district_id=district_id if district_id is not None else refs["district"],
                block_id=block_id if block_id is not None else refs["block"],
                pincode=pincode,
                experience_years=experience_years,
                profile_completeness=profile_completeness,
                honour_score=honour_score,
                honour_label="Average",
                jobs_completed=jobs_completed,
                is_available=is_available,
                available_updated_at=(
                    available_updated_at if available_updated_at is not None else now
                ),
                avg_response_seconds=avg_response_seconds,
            )
        )
        if add_trade:
            uow.session.raw.add(
                WorkerTrade(
                    worker_id=profile_id,
                    trade_id=trade_id if trade_id is not None else refs["trade"],
                    is_primary=True,
                )
            )
        if consents:
            for notice in ("terms", "privacy_notice"):
                version, content = _NOTICES[notice]
                uow.session.raw.add(
                    Consent(
                        user_id=user_id,
                        role="worker",
                        consent_type=notice,
                        version=version,
                        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                        language="en",
                        granted=True,
                        granted_at=now,
                    )
                )
    return user_id


async def add_honour_event(
    sessions: Any,
    *,
    user_id: uuid.UUID,
    event_type: str,
    created_at: dt.datetime,
    sequence_no: int,
    reverses_event_id: uuid.UUID | None = None,
) -> HonourEvent:
    """One verified work-history occurrence (M6 reliability input)."""
    async with UnitOfWork(sessions) as uow:
        row = HonourEvent(
            id=uuid.uuid4(),
            user_id=user_id,
            role="worker",
            event_type=event_type,
            delta=0,
            effective_delta=0,
            score_before=50,
            score_after=50,
            sequence_no=sequence_no,
            reason="discovery-test",
            actor_type="system",
            idempotency_key=f"honour-test:{user_id}:{sequence_no}",
            reverses_event_id=reverses_event_id,
            created_at=created_at,
        )
        uow.session.raw.add(row)
        await uow.session.flush()
        result = row
    return result


async def add_booking_assignment(
    sessions: Any,
    *,
    worker_id: uuid.UUID,
    job_id: uuid.UUID,
    employer_id: uuid.UUID,
    now: dt.datetime,
    status: str = "booked",
) -> uuid.UUID:
    """Synthetic booking assignment (Prompt 12 fixture; exclusion contract only).

    The terms snapshot deliberately carries only ``wage_per_day_paise``: the
    synthetic fixtures' snapshot has no date schema and none is invented here.
    """
    assignment_id = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            BookingAssignment(
                id=assignment_id,
                job_id=job_id,
                employer_id=employer_id,
                worker_id=worker_id,
                status=status,
                payment_mode="RECORD_ONLY",
                provider=None,
                terms_snapshot={"wage_per_day_paise": 60000},
                snapshot_version=1,
                accepted_at=now,
                booking_deadline=now + dt.timedelta(hours=6),
            )
        )
        await uow.session.flush()
    return assignment_id


async def add_booking_reservation(
    sessions: Any,
    *,
    assignment_id: uuid.UUID,
    worker_id: uuid.UUID,
    start: dt.datetime,
    end: dt.datetime,
    slot_no: int = 0,
    active: bool = True,
) -> None:
    """Synthetic booking reservation with a half-open ``[start, end)`` slot."""
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            BookingReservation(
                assignment_id=assignment_id,
                worker_id=worker_id,
                slot_no=slot_no,
                slot=Range(start, end, bounds="[)"),
                active=active,
            )
        )


async def interest_history(sessions: Any, job_id: uuid.UUID) -> list[tuple[str | None, str]]:
    """The append-only interest history of one job, chronological."""
    async with UnitOfWork(sessions) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(JobInterestEvent)
                    .where(JobInterestEvent.job_id == job_id)
                    .order_by(JobInterestEvent.created_at, JobInterestEvent.id)
                )
            ).scalars()
        )
    return [(row.from_status, row.to_status) for row in rows]


async def interest_rows_for(sessions: Any, job_id: uuid.UUID) -> list[JobInterest]:
    async with UnitOfWork(sessions) as uow:
        result = list(
            (
                await uow.session.execute(select(JobInterest).where(JobInterest.job_id == job_id))
            ).scalars()
        )
    return result


async def job_row(sessions: Any, job_id: uuid.UUID) -> Job:
    async with UnitOfWork(sessions) as uow:
        result = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
    return cast(Job, result)


async def add_job_row(
    sessions: Any,
    *,
    employer_id: uuid.UUID,
    employer_profile_id: uuid.UUID,
    refs: dict[str, uuid.UUID],
    now: dt.datetime,
    start_date: dt.date,
    end_date: dt.date | None = None,
    pincode: str | None = "752100",
    district_id: uuid.UUID | None = None,
    block_id: uuid.UUID | None = None,
    trade_id: uuid.UUID | None = None,
    status: str = "OPEN",
    is_hidden: bool = False,
    visibility_expires_at: dt.datetime | None = None,
    start_time: dt.time = dt.time(9, 0),
    shift_end_time: dt.time = dt.time(17, 0),
) -> uuid.UUID:
    """Insert one job row directly (blast/handler fixtures)."""
    async with UnitOfWork(sessions) as uow:
        job = Job(
            code=f"JOB-T{uuid.uuid4().hex[:8].upper()}",
            employer_id=employer_id,
            employer_profile_id=employer_profile_id,
            title="Discovery fixture job",
            description="Fixture.",
            time_zone="Asia/Kolkata",
            address_text="Fixture address",
            pincode=pincode,
            workers_needed=1,
            status=status,
            funding_plan="full_upfront",
            is_hidden=is_hidden,
            version=1,
            created_at=now,
            updated_at=now,
            last_activity_at=now,
            trade_id=trade_id if trade_id is not None else refs["trade"],
            job_type="per_day",
            start_date=start_date,
            end_date=end_date or start_date,
            start_time=start_time,
            shift_end_time=shift_end_time,
            wage_per_day_paise=60000,
            days_count=1 if end_date is None else (end_date - start_date).days + 1,
            state_id=refs["state"],
            district_id=district_id if district_id is not None else refs["district"],
            block_id=block_id if block_id is not None else refs["block"],
            visibility_expires_at=visibility_expires_at,
        )
        uow.session.raw.add(job)
        await uow.session.flush()
        result = job.id
    return result


async def claim_and_run(
    sessions: Any,
    clock: Any,
    *,
    action_type: str,
    entity_id: uuid.UUID,
    settings: Any = None,
) -> dict[str, Any]:
    """Claim one due action exactly as the engine does, then run its handler.

    Business locks precede the fence inside the handler; completion commits
    with the business effect in one caller-owned transaction.

    Raises ``RuntimeError`` when nothing of that type is claimable for the
    entity (already cancelled or superseded). Use
    :func:`claim_and_run_optional` when "not claimable" is an expected outcome.
    """
    outcome = await claim_and_run_optional(
        sessions,
        clock,
        action_type=action_type,
        entity_id=entity_id,
        settings=settings,
    )
    if outcome is None:
        raise RuntimeError(f"no claimable {action_type} action for {entity_id}")
    return outcome


async def claim_and_run_optional(
    sessions: Any,
    clock: Any,
    *,
    action_type: str,
    entity_id: uuid.UUID,
    settings: Any = None,
) -> dict[str, Any] | None:
    """Like :func:`claim_and_run`, but ``None`` when nothing is claimable.

    The engine only ever claims rows that are due and still current, so "no row"
    is a real, expected answer: the business transition already cancelled or
    superseded the action.
    """
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler import service as scheduler_service
    from app.modules.scheduler.contracts import Claim, HandlerContext
    from app.modules.scheduler.handlers import production_registry

    async with UnitOfWork(sessions) as uow:
        rows = await scheduler_repository.claim_due(
            uow.session, now=clock.now(), limit=10, max_attempts=5, lease_seconds=60
        )
        target = next(
            (r for r in rows if r.entity_id == entity_id and r.action_type == action_type),
            None,
        )
        # The engine claims a batch and then runs every row. This helper runs one
        # row, so the rest of the batch is handed back untouched instead of being
        # left leased: an idle claim would otherwise strand a sibling timer in
        # ``running`` for the rest of the test.
        for row in rows:
            if row is target:
                continue
            row.status = "pending"
            row.attempts -= 1
            row.lease_token = None
            row.lease_expires_at = None
            row.claimed_at = None
    if target is None:
        # Nothing of that type is due for this entity: the action was cancelled or
        # superseded before its deadline, which is the primary no-op path.
        return None
    row = target
    claim = Claim(
        action_id=row.id,
        action_type=row.action_type,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        logical_key=row.logical_key,
        payload=dict(row.payload or {}),
        lease_token=row.lease_token,
        fencing_token=row.fencing_token,
        attempts=row.attempts,
        original_run_at=row.original_run_at,
    )
    handler = production_registry().get(action_type)
    assert handler is not None
    async with UnitOfWork(sessions) as uow:
        ctx = HandlerContext(session=uow.session, claim=claim, clock=clock, settings=settings)
        result = await handler.run(ctx)  # type: ignore[arg-type]
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler_service.complete_locked(fenced, result=result, now=clock.now())
        outcome = dict(result.result or {})
    return outcome


async def outbox_events(sessions: Any, *, event_type: str) -> list[Any]:
    from app.db.models.trust_ops import OutboxEvent

    async with UnitOfWork(sessions) as uow:
        result = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == event_type)
                )
            ).scalars()
        )
    return result
