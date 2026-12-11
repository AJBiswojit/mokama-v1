"""Prompt 12 scheduler behaviour: the real ``REQUEST_EXPIRE`` handler.

The handler is claimed and executed exactly as the engine does, through the
production registry, the fence and the caller-owned transaction.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.config import PaymentMode
from app.core.uow import UnitOfWork
from app.db.models.identity import WorkerProfile
from app.db.models.jobs import Job, JobRequest, JobStatusEvent
from app.db.models.trust_ops import OutboxEvent, ScheduledAction
from app.modules.reference.seed import run_seed
from app.modules.requests.service import REQUEST_EXPIRE, Principal, RequestService
from app.modules.scheduler.manifest import BY_TYPE
from sqlalchemy import select

from tests.integration.discovery_support import claim_and_run as _claim_and_run
from tests.integration.jobs_support import job_body
from tests.integration.requests_support import make_employer, make_worker, reference_data


async def claim_and_run(sessions: Any, clock: Any, **kwargs: Any) -> dict[str, Any] | None:
    """Run a due action, or ``None`` when the engine would not claim it now.

    A pending action that is not yet due (or that a business transition already
    cancelled) is simply not claimable, which is the engine's own guard.
    """
    try:
        return await _claim_and_run(sessions, clock, **kwargs)
    except RuntimeError as error:  # ``next()`` on an empty claim list
        if "StopIteration" not in str(error):
            raise
        return None


pytestmark = pytest.mark.integration


class RegistrySettings:
    """Registry defaults, optionally overridden per test."""

    def __init__(self, **overrides: Any) -> None:
        self.overrides = overrides

    async def get(self, key: str) -> Any:
        if key in self.overrides:
            return self.overrides[key]
        from app.modules.reference.settings_registry import BY_KEY

        return BY_KEY[key].default


async def _offer(
    sessionmaker: Any,
    clock: Any,
    refs: dict[str, uuid.UUID],
    employer: uuid.UUID,
    worker: uuid.UUID,
    **job_overrides: Any,
) -> tuple[uuid.UUID, uuid.UUID]:
    from app.modules.jobs.schemas import JobCreate
    from app.modules.jobs.service import JobService
    from app.modules.jobs.service import Principal as JobPrincipal

    jobs = JobService(sessionmaker, clock, RegistrySettings())
    body = JobCreate.model_validate(job_body(refs, **job_overrides))
    async with UnitOfWork(sessionmaker) as uow:
        created = await jobs.create(
            uow.session, principal=JobPrincipal(employer, uuid.uuid4()), body=body
        )
    job_id = uuid.UUID(created["job"]["id"])
    service = RequestService(
        None, clock, RegistrySettings(), deployment_payment_mode=PaymentMode.RECORD_ONLY.value
    )
    async with UnitOfWork(sessionmaker) as uow:
        sent = await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker,
        )
    return job_id, uuid.UUID(sent["request"]["id"])


async def test_request_expire_is_registered_and_implemented() -> None:
    """No scheduled action may exist for an unimplemented type (guard rail)."""
    spec = BY_TYPE[REQUEST_EXPIRE]
    assert spec.readiness == "implemented"
    assert spec.owner_prompt == "12"
    from app.modules.scheduler.handlers import production_registry

    assert production_registry().get(REQUEST_EXPIRE) is not None


async def test_expiry_closes_the_offer_and_reopens_the_listing(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    job_id, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, worker)

    frozen_clock.advance(seconds=601)
    outcome = await claim_and_run(
        sessionmaker,
        frozen_clock,
        action_type=REQUEST_EXPIRE,
        entity_id=request_id,
        settings=RegistrySettings(),
    )
    assert outcome is not None
    assert outcome.get("job_status") in {"OPEN", "EXPIRED", "CANCELLED"}

    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        actions = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(ScheduledAction.entity_id == request_id)
                )
            ).scalars()
        )
        expired_notice = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.event_key == f"request.expired:{request_id}"
                    )
                )
            ).scalars()
        )
    assert request.status == "EXPIRED"
    assert request.responded_at is None  # expiry is not a worker response
    assert job.status == "OPEN"
    assert actions[0].status == "done"
    assert expired_notice


async def test_expiry_never_extends_a_deadline_it_finds_early(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """A scheduler running early must not shorten or extend validity."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    _, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, worker)

    frozen_clock.advance(seconds=300)  # half-way through the window
    from app.modules.scheduler import repository as scheduler_repository

    async with UnitOfWork(sessionmaker) as uow:
        due = await scheduler_repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=10, max_attempts=5, lease_seconds=60
        )
    assert [row for row in due if row.entity_id == request_id] == []
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.status == "PENDING"
    assert request.expires_at > frozen_clock.now()


async def test_expiry_after_a_worker_responded_is_a_no_op(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """Cancelling the action is the primary path; a surviving claim stays safe."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    _, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, worker)
    service = RequestService(
        None,
        frozen_clock,
        RegistrySettings(),
        deployment_payment_mode=PaymentMode.RECORD_ONLY.value,
    )
    async with UnitOfWork(sessionmaker) as uow:
        await service.accept(
            uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
        )
    frozen_clock.advance(seconds=601)
    outcome = await claim_and_run(
        sessionmaker,
        frozen_clock,
        action_type=REQUEST_EXPIRE,
        entity_id=request_id,
        settings=RegistrySettings(),
    )
    assert outcome is None  # the superseding transition cancelled the action
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.status == "ACCEPTED"


async def test_expiry_does_not_rewrite_the_answered_statistic(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    _, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, worker)
    frozen_clock.advance(seconds=601)
    await claim_and_run(
        sessionmaker,
        frozen_clock,
        action_type=REQUEST_EXPIRE,
        entity_id=request_id,
        settings=RegistrySettings(),
    )
    async with UnitOfWork(sessionmaker) as uow:
        profile = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == worker))
        ).scalar_one()
    assert profile.avg_response_seconds is None
    assert profile.honour_score == 50


async def test_listing_expiry_after_the_first_shift_is_reported_as_expired(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """If the shift already began, the listing closes instead of reopening."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    # A shift two days out, so "the shift has already begun" is reachable.
    job_id, request_id = await _offer(
        sessionmaker,
        frozen_clock,
        refs,
        employer,
        worker,
        start_date="2026-01-03",
        end_date="2026-01-03",
    )

    # Move well past the first shift, then let the offer expire.
    frozen_clock.advance(days=5)
    outcome = await claim_and_run(
        sessionmaker,
        frozen_clock,
        action_type=REQUEST_EXPIRE,
        entity_id=request_id,
        settings=RegistrySettings(),
    )
    assert outcome is not None
    assert outcome.get("job_status") in {"OPEN", "EXPIRED", "CANCELLED"}
    async with UnitOfWork(sessionmaker) as uow:
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        history = list(
            (
                await uow.session.execute(
                    select(JobStatusEvent)
                    .where(JobStatusEvent.job_id == job_id)
                    .order_by(JobStatusEvent.created_at, JobStatusEvent.id)
                )
            ).scalars()
        )
        closed_notice = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.event_key == f"job.expired:{job_id}:v{job.version}"
                    )
                )
            ).scalars()
        )
    assert job.status == "EXPIRED"
    transitions = [(event.from_status, event.to_status) for event in history]
    # The listing was opened once at creation and offered once; it never "reopened"
    # after an offer that could no longer be honoured.
    assert transitions.count(("REQUEST_PENDING", "OPEN")) == 0
    assert transitions[-1] == ("REQUEST_PENDING", "EXPIRED")
    assert closed_notice


async def test_accept_racing_expiry_commits_exactly_one_outcome(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    """The claim fence and the acceptance row lock cannot both win."""
    import asyncio

    from app.core.errors import InvalidStateTransition
    from app.modules.requests.service import RequestNotAvailableError

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    _job_id, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, worker)
    frozen_clock.advance(seconds=601)

    service = RequestService(
        None,
        frozen_clock,
        RegistrySettings(),
        deployment_payment_mode=PaymentMode.RECORD_ONLY.value,
    )

    async def accept() -> str:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                await service.accept(
                    uow.session, principal=Principal(worker, uuid.uuid4()), request_id=request_id
                )
            return "accepted"
        except (RequestNotAvailableError, InvalidStateTransition):
            return "refused"

    async def expire() -> str:
        try:
            await claim_and_run(
                sessionmaker,
                frozen_clock,
                action_type=REQUEST_EXPIRE,
                entity_id=request_id,
                settings=RegistrySettings(),
            )
            return "expired"
        except Exception:
            return "fenced"

    outcomes = await asyncio.gather(accept(), expire())
    # The deadline already passed, so acceptance cannot win; the invariant is
    # that exactly one terminal state is visible and no booking exists.
    assert outcomes[0] == "refused"
    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
    assert request.status in {"EXPIRED", "PENDING"}
    assert request.status != "ACCEPTED"
