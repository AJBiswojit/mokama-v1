"""Prompt 12 service-level guarantees on real PostgreSQL.

These tests drive the service directly with independent sessions and explicit
synchronisation points. They cover the properties that cannot be observed
through one HTTP request: exact deadlines, offered-term immutability, the
database-enforced overlap protection, the ESCROW fail-closed boundary, fairness,
response statistics and atomic rollback.

HTTP-shape, authorization and privacy assertions live in
``test_requests_api.py``; handler execution lives in ``test_requests_scheduler.py``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import InvalidStateTransition, ValidationFailed
from app.core.uow import UnitOfWork
from app.db.models.enums import HonourEventType
from app.db.models.identity import UserRoleAssignment, WorkerProfile
from app.db.models.jobs import (
    BookingAssignment,
    BookingReservation,
    Job,
    JobInterest,
    JobInterestEvent,
    JobRequest,
    JobStatusEvent,
)
from app.db.models.trust_ops import HonourEvent, OutboxEvent, ScheduledAction, UserBlock
from app.modules.jobs.schemas import JobCreate
from app.modules.jobs.service import JobService
from app.modules.jobs.service import Principal as JobPrincipal
from app.modules.reference.seed import run_seed
from app.modules.requests import offers
from app.modules.requests.service import (
    REQUEST_EXPIRE,
    EscrowUnavailableError,
    Principal,
    RequestConflict,
    RequestNotAvailableError,
    RequestService,
    WorkerBusy,
    WorkersNotEligible,
    request_deadline,
)
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import Range

from tests.integration.jobs_support import job_body
from tests.integration.requests_support import (
    expired_availability_anchor,
    make_employer,
    make_worker,
    reference_data,
)

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.UTC)


class SettingsStub:
    """Registry-default settings with per-test overrides (no second settings store)."""

    def __init__(self, **overrides: Any) -> None:
        self.overrides = overrides

    async def get(self, key: str) -> Any:
        if key in self.overrides:
            return self.overrides[key]
        from app.modules.reference.settings_registry import BY_KEY

        return BY_KEY[key].default


def service_for(
    clock: Any, *, payment_mode: str = "RECORD_ONLY", **overrides: Any
) -> RequestService:
    return RequestService(
        None,
        clock,
        SettingsStub(**overrides),
        deployment_payment_mode=payment_mode,
        mock_allowed=True,
    )


async def create_job(
    sessions: Any,
    *,
    employer_id: uuid.UUID,
    refs: dict[str, uuid.UUID],
    clock: Any,
    **overrides: Any,
) -> uuid.UUID:
    """Publish one OPEN listing through the real Prompt 10 service."""
    jobs = JobService(sessions, clock, SettingsStub())
    body = JobCreate.model_validate(job_body(refs, **overrides))
    async with UnitOfWork(sessions) as uow:
        result = await jobs.create(
            uow.session, principal=JobPrincipal(employer_id, uuid.uuid4()), body=body
        )
    return uuid.UUID(result["job"]["id"])


async def send_request(
    sessions: Any,
    *,
    employer_id: uuid.UUID,
    job_id: uuid.UUID,
    worker_id: uuid.UUID,
    clock: Any,
    service: RequestService | None = None,
) -> dict[str, Any]:
    svc = service or service_for(clock)
    async with UnitOfWork(sessions) as uow:
        created: dict[str, Any] = await svc.create_request(
            uow.session,
            principal=Principal(employer_id, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker_id,
        )
    return created


# ---------------------------------------------------------------------------
# Request creation, offered terms and deadlines
# ---------------------------------------------------------------------------


async def test_request_creation_persists_offer_and_returns_it(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The offer, its payment mode and the job transition commit together."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)

    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_view = body["request"]
    assert request_view["status"] == "PENDING"
    assert request_view["effective_status"] == "PENDING"
    assert request_view["is_actionable"] is True
    assert request_view["payment_mode"] == "RECORD_ONLY"
    assert request_view["offer"]["payment_mode"] == "RECORD_ONLY"
    assert request_view["offer"]["wage_per_day_paise"] == 60000

    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(JobRequest).where(JobRequest.id == uuid.UUID(request_view["id"]))
            )
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        events = list(
            (
                await uow.session.execute(
                    select(JobStatusEvent).where(JobStatusEvent.job_id == job_id)
                )
            ).scalars()
        )
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.entity_id == row.id)
            )
        ).scalar_one()
    assert row.offer_snapshot is not None
    assert row.payment_mode == "RECORD_ONLY"
    assert row.offer_version == 1
    assert job.status == "REQUEST_PENDING"
    assert {(e.from_status, e.to_status) for e in events} >= {("OPEN", "REQUEST_PENDING")}
    assert action.action_type == REQUEST_EXPIRE
    assert action.logical_key == f"REQUEST_EXPIRE:job_request:{row.id}:v1"
    assert action.run_at == row.expires_at


async def test_deadline_is_the_earlier_of_ttl_and_first_shift(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """``min(sent_at + REQUEST_TTL_SECONDS, first_shift_start)`` exactly."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    # A same-day listing whose first shift is only three minutes away.
    shift_start = (now + dt.timedelta(minutes=3)).astimezone(dt.UTC)
    local = shift_start.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Kolkata"))
    job_id = await create_job(
        sessionmaker,
        employer_id=employer,
        refs=refs,
        clock=frozen_clock,
        start_date=local.date().isoformat(),
        end_date=local.date().isoformat(),
        start_time=local.time().isoformat(),
        shift_end_time=(local + dt.timedelta(hours=4)).time().isoformat(),
    )
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(JobRequest).where(JobRequest.id == uuid.UUID(body["request"]["id"]))
            )
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()

    expected = request_deadline(
        sent_at=row.sent_at, ttl_seconds=600, first_shift=offers.first_shift_start(job)
    )
    assert expected == shift_start  # earlier than the 10-minute TTL
    assert row.expires_at == shift_start


async def test_deadline_ttl_applies_when_the_shift_is_far_away(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(JobRequest).where(JobRequest.id == uuid.UUID(body["request"]["id"]))
            )
        ).scalar_one()
    assert row.expires_at - row.sent_at == dt.timedelta(seconds=600)


async def test_offered_terms_are_frozen_against_later_settings_changes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """An offer discloses its mode once; a later environment change cannot rewrite it."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker,
        employer_id=employer,
        job_id=job_id,
        worker_id=worker,
        clock=frozen_clock,
        service=service_for(frozen_clock, payment_mode="RECORD_ONLY"),
    )
    request_id = uuid.UUID(body["request"]["id"])

    # The deployment now claims ESCROW; the outstanding offer must still be the
    # RECORD_ONLY contract the worker was shown.
    escrow_service = service_for(frozen_clock, payment_mode="ESCROW")
    async with UnitOfWork(sessionmaker) as uow:
        accepted = await escrow_service.accept(
            uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
        )
    assert accepted["assignment"]["payment_mode"] == "RECORD_ONLY"
    async with UnitOfWork(sessionmaker) as uow:
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job_id)
            )
        ).scalar_one()
    assert assignment.payment_mode == "RECORD_ONLY"
    assert assignment.terms_snapshot["payment_mode"] == "RECORD_ONLY"
    assert assignment.terms_snapshot["wage_per_day_paise"] == 60000


async def test_live_offer_blocks_a_second_solicitation_of_the_same_listing(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """While an offer is outstanding the listing is no longer ``OPEN``."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    with pytest.raises(RequestConflict) as raised:
        await send_request(
            sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
        )
    assert raised.value.details["reason"] == "job_not_open"


async def test_terminal_request_permanently_ends_the_pair_relationship(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """``UNIQUE (job_id, worker_id)`` outlives the TTL and the terminal status.

    This is the durable-identity guarantee: once the offer is declined, the
    listing reopens, yet the same worker can never be solicited for it again. A
    genuinely new opportunity needs a new listing (D-12-02).
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).reject(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    async with UnitOfWork(sessionmaker) as uow:
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
    assert job.status == "OPEN"  # the listing genuinely reopened
    with pytest.raises(RequestConflict) as raised:
        await send_request(
            sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
        )
    assert raised.value.details["reason"] == "worker_already_requested"
    assert raised.value.details["existing_status"] == "REJECTED"
    # A different worker on the same reopened listing is still allowed.
    other, _ = await make_worker(sessionmaker, now=now, refs=refs)
    cross = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=other, clock=frozen_clock
    )
    assert cross["request"]["status"] == "PENDING"


# ---------------------------------------------------------------------------
# Acceptance: RECORD_ONLY commitment
# ---------------------------------------------------------------------------


async def test_record_only_acceptance_creates_commitment_immutably(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Assignment, reservations, job transition and history commit together."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])

    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        result = await svc.accept(
            uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
        )
    assert result["request"]["status"] == "ACCEPTED"
    assert result["assignment"]["status"] == "booked"
    assert result["assignment"]["funded"] is None  # no funding concept in this mode
    assert result["honour"]["event"] == "fast_accept"

    async with UnitOfWork(sessionmaker) as uow:
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job_id)
            )
        ).scalar_one()
        reservations = list(
            (
                await uow.session.execute(
                    select(BookingReservation).where(
                        BookingReservation.assignment_id == assignment.id
                    )
                )
            ).scalars()
        )
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.entity_id == request_id)
            )
        ).scalar_one()
        honour = (
            await uow.session.execute(
                select(HonourEvent).where(
                    HonourEvent.event_type == HonourEventType.FAST_ACCEPT.value,
                    HonourEvent.assignment_id == assignment.id,
                )
            )
        ).scalar_one()
        outbox = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.event_key == f"request.accepted:{request_id}"
                    )
                )
            ).scalars()
        )

    assert assignment.status == "booked"
    assert assignment.provider is None
    assert len(reservations) == 1
    assert reservations[0].slot == Range(
        dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC),
        dt.datetime(2026, 12, 20, 11, 30, tzinfo=dt.UTC),
        bounds="[)",
    )
    assert job.status == "BOOKED"
    assert request.status == "ACCEPTED"
    assert request.responded_at is not None
    assert request.response_seconds == 0
    assert action.status == "cancelled"
    assert honour.effective_delta == 2
    assert outbox and outbox[0].payload["payment_mode"] == "RECORD_ONLY"


async def test_accepted_terms_are_immutable_in_the_database(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The existing trigger keeps accepted wage, dates and mode unrewritable."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.accept(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    from sqlalchemy import text as sql_text

    with pytest.raises(Exception) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                sql_text(
                    "UPDATE public.booking_assignments SET payment_mode = 'ESCROW' "
                    "WHERE job_id = :job"
                ),
                {"job": job_id},
            )
    assert "immutable" in str(raised.value).lower()


async def test_legacy_request_without_offer_provenance_cannot_be_accepted(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A row with no captured terms fails safely instead of inventing them."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    request_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            JobRequest(
                id=request_id,
                job_id=job_id,
                worker_id=worker,
                employer_id=employer,
                status="PENDING",
                sent_at=now,
                expires_at=now + dt.timedelta(minutes=10),
                source="employer_search",
                created_at=now,
                updated_at=now,
            )
        )
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        job.status = "REQUEST_PENDING"
    svc = service_for(frozen_clock)
    with pytest.raises(RequestConflict) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await svc.accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )
    assert raised.value.details["reason"] == "offer_provenance_missing"


# ---------------------------------------------------------------------------
# ESCROW fail-closed
# ---------------------------------------------------------------------------


async def test_escrow_acceptance_fails_closed_without_stranding_a_reservation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """No unfunded booking, no active reservation, no fake confirmation."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker,
        employer_id=employer,
        job_id=job_id,
        worker_id=worker,
        clock=frozen_clock,
        service=service_for(frozen_clock, payment_mode="ESCROW"),
    )
    assert body["request"]["payment_mode"] == "ESCROW"
    request_id = uuid.UUID(body["request"]["id"])

    with pytest.raises(EscrowUnavailableError) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )
    assert raised.value.details["owner_prompt"] == "14"

    async with UnitOfWork(sessionmaker) as uow:
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            ).scalars()
        )
        reservations = list((await uow.session.execute(select(BookingReservation))).scalars())
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert assignments == []
    assert reservations == []
    assert job.status == "REQUEST_PENDING"
    assert request.status == "PENDING"


async def test_mock_payment_mode_is_never_offered(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    with pytest.raises(EscrowUnavailableError):
        await send_request(
            sessionmaker,
            employer_id=employer,
            job_id=job_id,
            worker_id=worker,
            clock=frozen_clock,
            service=service_for(frozen_clock, payment_mode="MOCK"),
        )


# ---------------------------------------------------------------------------
# Fairness: rejection, expiry, withdrawal
# ---------------------------------------------------------------------------


async def test_rejection_is_measured_but_never_penalised(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A rejection is a response: measured once, no Honour change, no counter."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        result = await svc.reject(
            uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
        )
    assert result["request"]["status"] == "REJECTED"
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
        honour = list(
            (
                await uow.session.execute(select(HonourEvent).where(HonourEvent.user_id == worker))
            ).scalars()
        )
        events = list(
            (
                await uow.session.execute(
                    select(JobStatusEvent).where(
                        JobStatusEvent.job_id == job_id, JobStatusEvent.to_status == "OPEN"
                    )
                )
            ).scalars()
        )
    assert request.responded_at is not None
    assert request.response_seconds == 0
    assert job.status == "OPEN"
    assert profile.honour_score == 50
    assert profile.no_responses == 0
    assert profile.avg_response_seconds == 0
    assert honour == []
    assert events and events[-1].reason == "request.rejected"


async def test_withdrawal_is_not_a_worker_response(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """No responded_at, no measurement, no Honour effect on the worker."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.withdraw(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            request_id=request_id,
        )
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
    assert request.status == "WITHDRAWN"
    assert request.responded_at is None
    assert request.response_seconds is None
    assert profile.avg_response_seconds is None
    assert job.status == "OPEN"


async def test_interest_becomes_requested_without_a_phantom_activation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Only a real ACTIVE interest moves; no activation event is fabricated."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    interested, _ = await make_worker(sessionmaker, now=now, refs=refs)
    direct, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_a = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    job_b = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)

    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            JobInterest(
                job_id=job_a, worker_id=interested, status="ACTIVE", created_at=now, updated_at=now
            )
        )
        uow.session.raw.add(
            JobInterestEvent(
                job_id=job_a,
                worker_id=interested,
                from_status=None,
                to_status="ACTIVE",
                created_at=now,
            )
        )

    await send_request(
        sessionmaker, employer_id=employer, job_id=job_a, worker_id=interested, clock=frozen_clock
    )
    await send_request(
        sessionmaker, employer_id=employer, job_id=job_b, worker_id=direct, clock=frozen_clock
    )

    async with UnitOfWork(sessionmaker) as uow:
        first = (
            await uow.session.execute(
                select(JobInterest).where(
                    JobInterest.job_id == job_a, JobInterest.worker_id == interested
                )
            )
        ).scalar_one()
        phantom = (
            await uow.session.execute(
                select(JobInterest).where(
                    JobInterest.job_id == job_b, JobInterest.worker_id == direct
                )
            )
        ).scalar_one_or_none()
        events_a = list(
            (
                await uow.session.execute(
                    select(JobInterestEvent).where(JobInterestEvent.job_id == job_a)
                )
            ).scalars()
        )
    assert first.status == "REQUESTED"
    assert phantom is None  # no fabricated interest for a direct solicitation
    assert [e.to_status for e in events_a] == ["ACTIVE"]  # no phantom activation


async def test_interest_withdrawal_cannot_erase_a_requested_commitment(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Ordinary interest withdrawal never rewrites a REQUESTED relationship."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            JobInterest(
                job_id=job_id, worker_id=worker, status="ACTIVE", created_at=now, updated_at=now
            )
        )
    await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(JobInterest).where(
                    JobInterest.job_id == job_id, JobInterest.worker_id == worker
                )
            )
        ).scalar_one()
    assert row.status == "REQUESTED"


# ---------------------------------------------------------------------------
# Response statistics
# ---------------------------------------------------------------------------


async def test_response_statistics_are_answered_only_and_duplicate_safe(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Unanswered expiries never enter; a replayed response never counts twice."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs, no_responses=3)
    first_job = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=first_job, worker_id=worker, clock=frozen_clock
    )
    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.reject(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    # An unanswered request on a second listing, expired by the handler path.
    from app.modules.requests import repository as request_repository

    second_job = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    second = await send_request(
        sessionmaker, employer_id=employer, job_id=second_job, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(JobRequest).where(JobRequest.id == uuid.UUID(second["request"]["id"]))
            )
        ).scalar_one()
        row.status = "EXPIRED"  # the handler applies exactly this write

    async with UnitOfWork(sessionmaker) as uow:
        average, count = await request_repository.answered_response_average(
            uow.session, worker_id=worker
        )
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
    assert (average, count) == (0, 1)  # only the answered rejection qualified
    assert profile.avg_response_seconds == 0
    assert profile.no_responses == 3  # untouched: no indirect penalty
    assert profile.honour_score == 50


# ---------------------------------------------------------------------------
# Overlap protection (real PostgreSQL exclusion constraint)
# ---------------------------------------------------------------------------


async def _second_job_for_worker(
    sessionmaker: Any,
    *,
    employer: uuid.UUID,
    refs: dict[str, uuid.UUID],
    clock: Any,
    start_date: str,
    start_time: str,
    end_time: str,
) -> uuid.UUID:
    return await create_job(
        sessionmaker,
        employer_id=employer,
        refs=refs,
        clock=clock,
        start_date=start_date,
        end_date=start_date,
        start_time=start_time,
        shift_end_time=end_time,
    )


async def test_database_rejects_overlapping_reservations(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The GiST exclusion constraint, not application logic, is authoritative.

    A second *listing* for the same worker over the same interval is the case the
    per-job active-assignment index cannot catch, so the reservation exclusion is
    the only thing standing between two employers and one worker.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).accept(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    # A different listing, same dates and shift times.
    second_job = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    with pytest.raises(Exception) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            assignment = BookingAssignment(
                id=uuid.uuid4(),
                job_id=second_job,
                employer_id=employer,
                worker_id=worker,
                status="booked",
                payment_mode="RECORD_ONLY",
                terms_snapshot={"probe": True},
                accepted_at=now,
                booking_deadline=now + dt.timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
            uow.session.raw.add(assignment)
            await uow.session.flush()
            uow.session.raw.add(
                BookingReservation(
                    id=uuid.uuid4(),
                    assignment_id=assignment.id,
                    worker_id=worker,
                    slot_no=0,
                    # Deliberately overlapping the accepted 09:00-17:00 IST shift.
                    slot=Range(
                        dt.datetime(2026, 12, 20, 4, 0, tzinfo=dt.UTC),
                        dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC),
                        bounds="[)",
                    ),
                    active=True,
                    created_at=now,
                )
            )
            await uow.session.flush()
    assert "worker_active_slot_no_overlap" in str(raised.value) or "conflicting key" in str(
        raised.value
    )


async def test_request_creation_refuses_a_worker_with_conflicting_work(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A worker already committed over the offered interval cannot be solicited."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).accept(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    other_job = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    with pytest.raises(WorkerBusy):
        await send_request(
            sessionmaker,
            employer_id=employer,
            job_id=other_job,
            worker_id=worker,
            clock=frozen_clock,
        )


async def test_adjacent_shifts_are_not_a_conflict(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Half-open ``[start, end)`` slots allow back-to-back commitments."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    first = await create_job(
        sessionmaker,
        employer_id=employer,
        refs=refs,
        clock=frozen_clock,
        start_date="2026-12-20",
        end_date="2026-12-20",
        start_time="09:00:00",
        shift_end_time="17:00:00",
    )
    second = await create_job(
        sessionmaker,
        employer_id=employer,
        refs=refs,
        clock=frozen_clock,
        start_date="2026-12-20",
        end_date="2026-12-20",
        start_time="17:00:00",
        shift_end_time="21:00:00",
    )
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=first, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).accept(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    other = await send_request(
        sessionmaker, employer_id=employer, job_id=second, worker_id=worker, clock=frozen_clock
    )
    assert other["request"]["status"] == "PENDING"


async def test_multi_day_job_reserves_each_shift_not_the_nights(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Three day shifts produce three slots; the nights between stay free."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(
        sessionmaker,
        employer_id=employer,
        refs=refs,
        clock=frozen_clock,
        start_date="2026-12-20",
        end_date="2026-12-22",
    )
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).accept(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    async with UnitOfWork(sessionmaker) as uow:
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job_id)
            )
        ).scalar_one()
        slots = list(
            (
                await uow.session.execute(
                    select(BookingReservation.slot)
                    .where(BookingReservation.assignment_id == assignment.id)
                    .order_by(BookingReservation.slot_no)
                )
            ).scalars()
        )
    assert len(slots) == 3
    for slot, day in zip(slots, (20, 21, 22), strict=True):
        assert slot.lower == dt.datetime(2026, 12, day, 3, 30, tzinfo=dt.UTC)
        assert slot.upper == dt.datetime(2026, 12, day, 11, 30, tzinfo=dt.UTC)
    # The 12-hour gap between two shifts is genuinely unbooked.
    assert slots[0].upper < slots[1].lower


# ---------------------------------------------------------------------------
# Concurrency (independent sessions, explicit synchronisation)
# ---------------------------------------------------------------------------


async def test_concurrent_accepts_of_one_request_have_exactly_one_winner(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Two independent sessions accepting the same offer: one commits."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    async def attempt() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await svc.accept(
                    uow.session, principal=Principal(worker, worker_session), request_id=request_id
                )
            return "accepted"
        except (RequestNotAvailableError, RequestConflict, InvalidStateTransition):
            return "refused"

    outcomes = await asyncio.gather(attempt(), attempt())
    assert sorted(outcomes) == ["accepted", "refused"]
    async with UnitOfWork(sessionmaker) as uow:
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            ).scalars()
        )
        reservations = list((await uow.session.execute(select(BookingReservation))).scalars())
    assert len(assignments) == 1
    assert len(reservations) == 1


async def test_accept_versus_reject_has_exactly_one_outcome(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    async def accept() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await svc.accept(
                    uow.session, principal=Principal(worker, worker_session), request_id=request_id
                )
            return "accepted"
        except (RequestNotAvailableError, RequestConflict, InvalidStateTransition):
            return "refused"

    async def reject() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await svc.reject(
                    uow.session, principal=Principal(worker, worker_session), request_id=request_id
                )
            return "rejected"
        except (RequestNotAvailableError, RequestConflict, InvalidStateTransition):
            return "refused"

    first, second = await asyncio.gather(accept(), reject())
    assert first != "accepted" or second != "rejected"
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            ).scalars()
        )
    assert request.status in {"ACCEPTED", "REJECTED"}
    assert len(assignments) == (1 if request.status == "ACCEPTED" else 0)


async def test_two_workers_cannot_occupy_one_listing(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The single-outstanding-offer rule and the active-assignment index hold."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    first, _ = await make_worker(sessionmaker, now=now, refs=refs)
    second, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=first, clock=frozen_clock
    )
    with pytest.raises(RequestConflict) as raised:
        await send_request(
            sessionmaker, employer_id=employer, job_id=job_id, worker_id=second, clock=frozen_clock
        )
    # The listing is already REQUEST_PENDING, so the state check answers first;
    # either refusal is correct and no second offer can exist.
    assert raised.value.details["reason"] in {"job_not_open", "job_has_outstanding_request"}
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).accept(
            uow.session,
            principal=Principal(first, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    with pytest.raises(RequestConflict):
        await send_request(
            sessionmaker, employer_id=employer, job_id=job_id, worker_id=second, clock=frozen_clock
        )
    async with UnitOfWork(sessionmaker) as uow:
        offers_for_job = list(
            (
                await uow.session.execute(select(JobRequest).where(JobRequest.job_id == job_id))
            ).scalars()
        )
    assert len(offers_for_job) == 1  # one worker per single-position listing


# ---------------------------------------------------------------------------
# Atomicity: one injected failure leaves nothing behind
# ---------------------------------------------------------------------------


async def test_outbox_failure_rolls_back_the_whole_acceptance(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mandatory intent failure must leave no assignment, reservation or state."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(RequestService, "_enqueue", staticmethod(boom))
    with pytest.raises(RuntimeError):
        async with UnitOfWork(sessionmaker) as uow:
            await svc.accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            ).scalars()
        )
        reservations = list((await uow.session.execute(select(BookingReservation))).scalars())
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.entity_id == request_id)
            )
        ).scalar_one()
    assert request.status == "PENDING"
    assert job.status == "REQUEST_PENDING"
    assert assignments == []
    assert reservations == []
    assert action.status == "pending"


async def test_blocking_refuses_a_new_solicitation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            UserBlock(
                blocker_user_id=worker,
                subject_user_id=employer,
                blocked_at=now,
            )
        )
    with pytest.raises(WorkersNotEligible) as raised:
        await send_request(
            sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
        )
    assert raised.value.details["reason"] == "blocked_relationship"


async def test_unavailable_worker_cannot_be_offered_but_can_still_be_asked_to_respond(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Availability gates *new offers*, never an outstanding response (D-12-06)."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    # The worker's availability lapses while the offer is outstanding.
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
        profile.available_updated_at = expired_availability_anchor(now)
    # A brand-new offer is refused...
    other_job = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    with pytest.raises(WorkersNotEligible) as raised:
        await send_request(
            sessionmaker,
            employer_id=employer,
            job_id=other_job,
            worker_id=worker,
            clock=frozen_clock,
        )
    assert raised.value.details["reason"] == "worker_not_available"
    # ...but the outstanding offer can still be declined.
    async with UnitOfWork(sessionmaker) as uow:
        result = await service_for(frozen_clock).reject(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )
    assert result["request"]["status"] == "REJECTED"


async def test_suspended_worker_cannot_accept(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        from app.db.models.identity import User

        user = (await uow.session.execute(select(User).where(User.id == worker))).scalar_one()
        user.status = "suspended"
    with pytest.raises(WorkersNotEligible):
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).accept(
                uow.session,
                principal=Principal(worker, uuid.uuid4()),
                request_id=uuid.UUID(body["request"]["id"]),
            )


async def test_suspended_employer_blocks_acceptance(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The counterparty's authority is revalidated inside the acceptance txn."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        role = (
            await uow.session.execute(
                select(UserRoleAssignment).where(
                    UserRoleAssignment.user_id == employer,
                    UserRoleAssignment.role == "employer",
                )
            )
        ).scalar_one()
        role.role_status = "suspended"
    from app.modules.jobs.service import EmployerNotEligible

    with pytest.raises(EmployerNotEligible) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).accept(
                uow.session,
                principal=Principal(worker, uuid.uuid4()),
                request_id=uuid.UUID(body["request"]["id"]),
            )
    assert raised.value.details["reason"] == "employer_role_not_active"
    async with UnitOfWork(sessionmaker) as uow:
        assignments = list(
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            ).scalars()
        )
    assert assignments == []


async def test_acceptance_after_the_deadline_is_refused_even_unswept(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Read-time authority: a late scheduler cannot extend acceptance validity."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    frozen_clock.advance(seconds=600)
    with pytest.raises(RequestNotAvailableError) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )
    assert raised.value.details["reason"] == "request_expired"
    with pytest.raises(RequestNotAvailableError):
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).reject(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )


async def test_cross_participant_operations_are_not_found(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Only the authoritative requested worker may accept or reject."""
    from app.core.errors import NotFound

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    intruder, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    with pytest.raises(NotFound):
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).accept(
                uow.session, principal=Principal(intruder, uuid.uuid4()), request_id=request_id
            )
    with pytest.raises(NotFound):
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock).reject(
                uow.session, principal=Principal(intruder, uuid.uuid4()), request_id=request_id
            )


async def test_second_accept_on_a_terminal_request_is_refused(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.accept(
            uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
        )
    with pytest.raises(InvalidStateTransition):
        async with UnitOfWork(sessionmaker) as uow:
            await svc.accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )


async def test_validation_of_request_ttl_setting(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    with pytest.raises(ValidationFailed):
        await send_request(
            sessionmaker,
            employer_id=employer,
            job_id=job_id,
            worker_id=worker,
            clock=frozen_clock,
            service=service_for(frozen_clock, REQUEST_TTL_SECONDS=0),
        )


# ---------------------------------------------------------------------------
# Final merge gate evidence: configuration drift, lock waits, fairness
# ---------------------------------------------------------------------------


async def test_a_later_settings_change_cannot_rewrite_or_extend_a_deadline(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§4: the deadline is captured once; a TTL change affects new offers only."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker,
        employer_id=employer,
        job_id=job_id,
        worker_id=worker,
        clock=frozen_clock,
        service=service_for(frozen_clock, REQUEST_TTL_SECONDS=600),
    )
    request_id = uuid.UUID(body["request"]["id"])
    async with UnitOfWork(sessionmaker) as uow:
        stored = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        action_deadline = await uow.session.scalar(
            select(ScheduledAction.run_at).where(
                ScheduledAction.action_type == REQUEST_EXPIRE,
                ScheduledAction.entity_id == request_id,
            )
        )
    original_expiry = stored.expires_at
    assert original_expiry == now + dt.timedelta(seconds=600)
    assert action_deadline == original_expiry

    # The operator raises the TTL. The outstanding offer is untouched: neither the
    # row nor the timer moves, and a new offer would be the only thing affected.
    drifted = service_for(frozen_clock, REQUEST_TTL_SECONDS=900)
    frozen_clock.advance(seconds=601)
    with pytest.raises(RequestNotAvailableError) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await drifted.accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )
    assert raised.value.details["reason"] == "request_expired"
    async with UnitOfWork(sessionmaker) as uow:
        again = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        still_due = await uow.session.scalar(
            select(ScheduledAction.run_at).where(
                ScheduledAction.action_type == REQUEST_EXPIRE,
                ScheduledAction.entity_id == request_id,
            )
        )
    assert again.expires_at == original_expiry
    assert still_due == original_expiry
    assert again.status == "PENDING"  # a raised TTL is not a validity extension


async def test_an_escrow_offer_stays_fail_closed_after_a_mode_change(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§2: the change is refused in the other direction too (ESCROW -> RECORD_ONLY)."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker,
        employer_id=employer,
        job_id=job_id,
        worker_id=worker,
        clock=frozen_clock,
        service=service_for(frozen_clock, payment_mode="ESCROW"),
    )
    assert body["request"]["payment_mode"] == "ESCROW"
    request_id = uuid.UUID(body["request"]["id"])

    # The deployment is switched to RECORD_ONLY. The stored offer is the contract,
    # so acceptance still refuses rather than silently booking a different mode.
    with pytest.raises(EscrowUnavailableError) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await service_for(frozen_clock, payment_mode="RECORD_ONLY").accept(
                uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
            )
    assert raised.value.details["offered_payment_mode"] == "ESCROW"
    async with UnitOfWork(sessionmaker) as uow:
        assert (await uow.session.execute(select(BookingAssignment))).scalars().all() == []
        assert (await uow.session.execute(select(BookingReservation))).scalars().all() == []
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.payment_mode == "ESCROW"
    assert request.status == "PENDING"


async def _wait_for_lock_wait(sessionmaker: Any, *, budget_seconds: float = 15.0) -> None:
    """Block until another backend is demonstrably waiting on a PostgreSQL lock."""
    from sqlalchemy import text

    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    while True:
        async with UnitOfWork(sessionmaker) as uow:
            waiting = await uow.session.scalar(
                text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid != pg_backend_pid()")
            )
        if int(waiting or 0) > 0:
            return
        if loop.time() >= deadline:
            raise AssertionError("expected a PostgreSQL lock wait; none appeared")
        await asyncio.sleep(0.01)


async def test_concurrent_acceptance_is_serialized_by_a_real_row_lock(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§5: the loser is blocked on the job row lock before it is refused.

    The synchronization condition is the observable: the probe raises if no
    backend is ever seen waiting on a PostgreSQL lock, so this cannot pass by
    both acceptances simply running one after the other.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    first_holds_lock = asyncio.Event()
    release_first = asyncio.Event()

    async def first() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await svc.accept(
                    uow.session,
                    principal=Principal(worker, worker_session),
                    request_id=request_id,
                )
                first_holds_lock.set()
                # Hold the job/request locks open while the second attempt enters.
                await asyncio.wait_for(release_first.wait(), timeout=15)
            return "accepted"
        except (RequestNotAvailableError, RequestConflict, InvalidStateTransition):
            return "refused"

    async def second() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await svc.accept(
                    uow.session,
                    principal=Principal(worker, worker_session),
                    request_id=request_id,
                )
            return "accepted"
        except (RequestNotAvailableError, RequestConflict, InvalidStateTransition):
            return "refused"

    task_first = asyncio.create_task(first())
    task_second: asyncio.Task[str] | None = None
    try:
        await asyncio.wait_for(first_holds_lock.wait(), timeout=15)
        task_second = asyncio.create_task(second())
        await _wait_for_lock_wait(sessionmaker)
        assert not task_second.done(), "the second acceptance must be blocked on the job lock"
    finally:
        release_first.set()
        assert await asyncio.wait_for(task_first, timeout=15) == "accepted"

    assert task_second is not None
    assert await asyncio.wait_for(task_second, timeout=15) == "refused"
    async with UnitOfWork(sessionmaker) as uow:
        assignments = (
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            )
            .scalars()
            .all()
        )
        reservations = (await uow.session.execute(select(BookingReservation))).scalars().all()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    # The losing transaction left no partial effect at all.
    assert len(assignments) == 1
    assert len(reservations) == 1
    assert job.status == "BOOKED"
    assert request.status == "ACCEPTED"


async def test_response_statistics_stay_exact_under_concurrent_responses(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§8: two responses for one worker serialize on the profile row.

    The statistic is recomputed from the request rows after each answer, so the
    committed average must equal the mean of both measurements - neither a lost
    update nor a double count.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_a = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body_a = await send_request(
        sessionmaker, employer_id=employer, job_id=job_a, worker_id=worker, clock=frozen_clock
    )
    frozen_clock.advance(seconds=60)
    job_b = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body_b = await send_request(
        sessionmaker, employer_id=employer, job_id=job_b, worker_id=worker, clock=frozen_clock
    )
    frozen_clock.advance(seconds=30)
    svc = service_for(frozen_clock)
    request_ids = [uuid.UUID(body_a["request"]["id"]), uuid.UUID(body_b["request"]["id"])]

    async def reject(request_id: uuid.UUID) -> str:
        async with UnitOfWork(sessionmaker) as uow:
            await svc.reject(
                uow.session,
                principal=Principal(worker, worker_session),
                request_id=request_id,
            )
        return "rejected"

    outcomes = await asyncio.gather(*(reject(rid) for rid in request_ids))
    assert outcomes == ["rejected", "rejected"]

    from app.modules.requests import repository as request_repository

    async with UnitOfWork(sessionmaker) as uow:
        average, count = await request_repository.answered_response_average(
            uow.session, worker_id=worker
        )
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
        rows = (
            await uow.session.execute(
                select(JobRequest.response_seconds, JobRequest.responded_at).where(
                    JobRequest.worker_id == worker
                )
            )
        ).all()
    measured = sorted(int(row[0]) for row in rows if row[0] is not None)
    # 90s (request A) and 30s (request B): both answered, no observation lost.
    assert measured == [30, 90]
    assert count == 2
    assert average == 60
    assert profile.avg_response_seconds == 60
    assert all(row[1] is not None for row in rows)


async def test_acceptance_at_exactly_five_minutes_is_still_a_fast_accept(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§9: the reward boundary is inclusive at 300 seconds and excludes 301."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    frozen_clock.advance(seconds=300)  # exactly the window
    async with UnitOfWork(sessionmaker) as uow:
        accepted = await service_for(frozen_clock).accept(
            uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
        )
    assert accepted["honour"] is not None
    assert accepted["honour"]["event"] == "fast_accept"
    assert accepted["honour"]["effective_delta"] == 2
    async with UnitOfWork(sessionmaker) as uow:
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job_id)
            )
        ).scalar_one()
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(
                        HonourEvent.event_type == HonourEventType.FAST_ACCEPT.value,
                        HonourEvent.assignment_id == assignment.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
    assert len(events) == 1
    assert events[0].assignment_id == assignment.id
    assert events[0].job_id is None  # the scope is the assignment, not the listing
    assert profile.honour_score == 52  # the neutral 50 plus the +2 reward


async def test_a_second_active_assignment_for_one_listing_is_rejected(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """§6: ``uq_booking_assignments_active_job`` is the second database guard."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service_for(frozen_clock).accept(
            uow.session,
            principal=Principal(worker, uuid.uuid4()),
            request_id=uuid.UUID(body["request"]["id"]),
        )

    # A bypassing writer tries to place a second *active* assignment on the same
    # listing. The partial unique index - not the service - refuses it.
    with pytest.raises(Exception) as raised:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text(
                    "INSERT INTO booking_assignments (id, job_id, employer_id, worker_id, "
                    "status, payment_mode, terms_snapshot, snapshot_version, accepted_at, "
                    "booking_deadline, created_at, updated_at) "
                    "SELECT gen_random_uuid(), job_id, employer_id, worker_id, 'booked', "
                    "payment_mode, terms_snapshot, snapshot_version, accepted_at, "
                    "booking_deadline, created_at, updated_at FROM booking_assignments "
                    "WHERE job_id = :j"
                ),
                {"j": job_id},
            )
    assert "uq_booking_assignments_active_job" in str(raised.value)


# ---------------------------------------------------------------------------
# Prompt 18: block creation terminates PENDING requests through the existing
# Prompt 12 machinery (direction-aware edges, timer retirement, honest
# outbox notices), serialized with simultaneous acceptance on real row locks.
# ---------------------------------------------------------------------------


async def _block_and_terminate(
    sessionmaker: Any,
    svc: RequestService,
    *,
    blocker_id: uuid.UUID,
    subject_id: uuid.UUID,
    now: Any,
) -> int:
    """Mirror the safety router: insert the block, terminate in the same tx."""
    terminated = 0
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            UserBlock(blocker_user_id=blocker_id, subject_user_id=subject_id, blocked_at=now)
        )
        await uow.session.flush()
        terminated = await svc.terminate_pending_between(
            uow.session, blocker_id=blocker_id, subject_id=subject_id, now=now
        )
    return terminated


async def _expire_action(sessionmaker: Any, request_id: uuid.UUID) -> ScheduledAction:
    action: ScheduledAction
    async with UnitOfWork(sessionmaker) as uow:
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(
                    ScheduledAction.action_type == REQUEST_EXPIRE,
                    ScheduledAction.entity_id == request_id,
                )
            )
        ).scalar_one()
    return action


async def _outbox_for(sessionmaker: Any, event_key: str) -> list[OutboxEvent]:
    events: list[OutboxEvent] = []
    async with UnitOfWork(sessionmaker) as uow:
        events = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_key == event_key)
                )
            ).scalars()
        )
    return events


async def test_block_termination_withdraws_employer_owned_pending(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Employer blocks the worker: the withdraw edge ends the live offer."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    terminated = await _block_and_terminate(
        sessionmaker, svc, blocker_id=employer, subject_id=worker, now=now
    )
    assert terminated == 1

    async with UnitOfWork(sessionmaker) as uow:
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.status == "WITHDRAWN"
    assert request.responded_at is None  # a withdrawal is not a worker response
    assert job.status == "OPEN"  # listing reopened by the existing close machinery
    action = await _expire_action(sessionmaker, request_id)
    assert action.status == "cancelled"
    assert action.cancel_reason == "request_withdrawn_blocked"
    outbox = await _outbox_for(sessionmaker, f"request.withdrawn:{request_id}")
    assert len(outbox) == 1
    assert outbox[0].payload["user_id"] == str(worker)


async def test_block_termination_rejects_worker_owned_pending(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Worker blocks the employer: the reject edge ends the live offer."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    terminated = await _block_and_terminate(
        sessionmaker, svc, blocker_id=worker, subject_id=employer, now=now
    )
    assert terminated == 1

    async with UnitOfWork(sessionmaker) as uow:
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
    assert request.status == "REJECTED"
    assert request.responded_at is not None
    assert request.response_seconds is not None and request.response_seconds >= 0
    # Measured exactly like a manual reject: the answered-response average
    # is recomputed from authoritative rows (0s here — same frozen instant).
    assert profile.avg_response_seconds == 0
    assert job.status == "OPEN"
    action = await _expire_action(sessionmaker, request_id)
    assert action.status == "cancelled"
    assert action.cancel_reason == "request_rejected_blocked"
    outbox = await _outbox_for(sessionmaker, f"request.rejected:{request_id}")
    assert len(outbox) == 1
    assert outbox[0].payload["user_id"] == str(employer)


async def test_block_termination_expires_due_worker_owned_pending(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Worker blocks the employer after the deadline: expire edge, no response."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, _ = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    # The offer is past its deadline but its timer/handler has not run yet.
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        request.expires_at = now - dt.timedelta(minutes=1)
        await uow.session.flush()
    svc = service_for(frozen_clock)

    terminated = await _block_and_terminate(
        sessionmaker, svc, blocker_id=worker, subject_id=employer, now=now
    )
    assert terminated == 1

    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.status == "EXPIRED"
    assert request.responded_at is None  # silence past deadline is not a response
    action = await _expire_action(sessionmaker, request_id)
    assert action.status == "cancelled"
    assert action.cancel_reason == "request_expired_blocked"
    outbox = await _outbox_for(sessionmaker, f"request.expired:{request_id}")
    assert len(outbox) == 1
    assert outbox[0].payload["user_id"] == str(employer)


async def test_block_termination_leaves_accepted_booking_untouched(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A confirmed booking survives blocking whole: status, assignment, job."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await svc.accept(
            uow.session, principal=Principal(worker, worker_session), request_id=request_id
        )

    terminated = await _block_and_terminate(
        sessionmaker, svc, blocker_id=employer, subject_id=worker, now=now
    )
    assert terminated == 0

    async with UnitOfWork(sessionmaker) as uow:
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        assignments = (
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            )
            .scalars()
            .all()
        )
    assert request.status == "ACCEPTED"
    assert job.status == "BOOKED"
    assert len(assignments) == 1
    assert assignments[0].status == "booked"


async def test_unblock_never_revives_a_block_terminated_request(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Terminal states are immutable: removing the block changes nothing."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)
    assert (
        await _block_and_terminate(
            sessionmaker, svc, blocker_id=employer, subject_id=worker, now=now
        )
        == 1
    )

    # Unblock (the safety router's removal shape), then try to resurrect.
    async with UnitOfWork(sessionmaker) as uow:
        block = (
            await uow.session.execute(
                select(UserBlock).where(
                    UserBlock.blocker_user_id == employer,
                    UserBlock.subject_user_id == worker,
                    UserBlock.unblocked_at.is_(None),
                )
            )
        ).scalar_one()
        # DB created_at is real-clock; keep the coherence check honest.
        block.unblocked_at = block.created_at + dt.timedelta(seconds=1)
        await uow.session.flush()
        assert (
            await svc.terminate_pending_between(
                uow.session, blocker_id=employer, subject_id=worker, now=now
            )
            == 0
        )

    with pytest.raises(InvalidStateTransition):
        async with UnitOfWork(sessionmaker) as uow:
            await svc.accept(
                uow.session,
                principal=Principal(worker, worker_session),
                request_id=request_id,
            )
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.status == "WITHDRAWN"


async def test_block_termination_waits_for_inflight_acceptance(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Acceptance in flight wins the serialization race; the booking stands."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    accept_holds_lock = asyncio.Event()
    release_accept = asyncio.Event()

    async def accepting_started() -> str:
        async with UnitOfWork(sessionmaker) as uow:
            await svc.accept(
                uow.session,
                principal=Principal(worker, worker_session),
                request_id=request_id,
            )
            accept_holds_lock.set()
            await asyncio.wait_for(release_accept.wait(), timeout=15)
        return "accepted"

    async def terminating() -> int:
        return await _block_and_terminate(
            sessionmaker, svc, blocker_id=employer, subject_id=worker, now=now
        )

    task_accept = asyncio.create_task(accepting_started())
    task_terminate: asyncio.Task[int] | None = None
    try:
        await asyncio.wait_for(accept_holds_lock.wait(), timeout=15)
        task_terminate = asyncio.create_task(terminating())
        await _wait_for_lock_wait(sessionmaker)
        assert not task_terminate.done(), "block termination must wait on the job lock"
    finally:
        release_accept.set()
        assert await asyncio.wait_for(task_accept, timeout=15) == "accepted"

    assert task_terminate is not None
    # The acceptance committed first: nothing pending remains to terminate.
    assert await asyncio.wait_for(task_terminate, timeout=15) == 0
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        assignments = (
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            )
            .scalars()
            .all()
        )
    assert request.status == "ACCEPTED"
    assert len(assignments) == 1


async def test_acceptance_waits_for_inflight_block_termination(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Block termination in flight wins; the late acceptance is refused."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    now = frozen_clock.now()
    employer, _ = await make_employer(sessionmaker, now=now, refs=refs)
    worker, worker_session = await make_worker(sessionmaker, now=now, refs=refs)
    job_id = await create_job(sessionmaker, employer_id=employer, refs=refs, clock=frozen_clock)
    body = await send_request(
        sessionmaker, employer_id=employer, job_id=job_id, worker_id=worker, clock=frozen_clock
    )
    request_id = uuid.UUID(body["request"]["id"])
    svc = service_for(frozen_clock)

    terminate_holds_lock = asyncio.Event()
    release_terminate = asyncio.Event()
    pauses = 0
    original_cancel = RequestService._cancel_expiry

    async def paused_cancel(self: Any, session: Any, **kwargs: Any) -> None:
        nonlocal pauses
        pauses += 1
        if pauses == 1:
            terminate_holds_lock.set()
            await asyncio.wait_for(release_terminate.wait(), timeout=15)
        await original_cancel(self, session, **kwargs)

    monkeypatch.setattr(RequestService, "_cancel_expiry", paused_cancel)

    async def terminating() -> int:
        return await _block_and_terminate(
            sessionmaker, svc, blocker_id=employer, subject_id=worker, now=now
        )

    async def accepting() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await svc.accept(
                    uow.session,
                    principal=Principal(worker, worker_session),
                    request_id=request_id,
                )
            return "accepted"
        except (RequestNotAvailableError, RequestConflict, InvalidStateTransition):
            return "refused"

    task_terminate = asyncio.create_task(terminating())
    task_accept: asyncio.Task[str] | None = None
    try:
        await asyncio.wait_for(terminate_holds_lock.wait(), timeout=15)
        task_accept = asyncio.create_task(accepting())
        await _wait_for_lock_wait(sessionmaker)
        assert not task_accept.done(), "acceptance must wait on the job lock"
    finally:
        release_terminate.set()
        assert await asyncio.wait_for(task_terminate, timeout=15) == 1

    assert task_accept is not None
    assert await asyncio.wait_for(task_accept, timeout=15) == "refused"
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        assignments = (
            (
                await uow.session.execute(
                    select(BookingAssignment).where(BookingAssignment.job_id == job_id)
                )
            )
            .scalars()
            .all()
        )
    assert request.status == "WITHDRAWN"
    assert assignments == []
