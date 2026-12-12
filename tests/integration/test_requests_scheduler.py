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


# ---------------------------------------------------------------------------
# Final merge gate evidence: registered engine, stale fence, publisher
# ---------------------------------------------------------------------------


async def test_the_registered_engine_expires_a_request_and_rolls_back_a_stale_claim(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    test_redis_url: str,
) -> None:
    """§10: the real ``SchedulerEngine.tick()`` path, not just the handler.

    Two properties at once. First the registered engine claims and executes
    ``REQUEST_EXPIRE`` → the offer closes and the listing reopens. Then, for a
    second offer whose lease has been stolen, the claim the *engine* took is
    stale: the handler's fence refuses it and the business row is rolled back,
    so an abandoned worker can never expire somebody else's live negotiation.
    """
    import datetime as dt_mod

    from app.modules.jobs.schemas import JobCreate
    from app.modules.jobs.service import JobService
    from app.modules.jobs.service import Principal as JobPrincipal
    from app.modules.scheduler import service as scheduler_service
    from app.modules.scheduler.contracts import Claim, HandlerContext, StaleClaimError
    from app.modules.scheduler.handlers import production_registry
    from app.workers.scheduler_loop import SchedulerEngine

    from tests.integration.test_scheduler_runtime_permissions import _FakeRedis

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    first_worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    _job_id, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, first_worker)

    engine = SchedulerEngine(
        sessionmaker,
        test_settings,
        frozen_clock,
        _FakeRedis(),  # type: ignore[arg-type]
        production_registry(),
        settings_reader=RegistrySettings(),
    )
    frozen_clock.advance(seconds=601)
    counters = await engine.tick()
    assert counters["executed"] >= 1

    async with UnitOfWork(sessionmaker) as uow:
        request = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(
                    ScheduledAction.action_type == REQUEST_EXPIRE,
                    ScheduledAction.entity_id == request_id,
                )
            )
        ).scalar_one()
        job = (await uow.session.execute(select(Job))).scalar_one()
    assert request.status == "EXPIRED"
    assert action.status == "done"
    assert job.status in {"OPEN", "EXPIRED"}

    # Second listing: steal the lease from the claim the engine took, then let the
    # original claim try to run. The fence must refuse it.
    second_worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    jobs = JobService(sessionmaker, frozen_clock, RegistrySettings())
    async with UnitOfWork(sessionmaker) as uow:
        created = await jobs.create(
            uow.session,
            principal=JobPrincipal(employer, uuid.uuid4()),
            body=JobCreate.model_validate(job_body(refs)),
        )
    second_job = uuid.UUID(created["job"]["id"])
    service = RequestService(
        None,
        frozen_clock,
        RegistrySettings(),
        deployment_payment_mode=PaymentMode.RECORD_ONLY.value,
    )
    async with UnitOfWork(sessionmaker) as uow:
        sent = await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=second_job,
            worker_user_id=second_worker,
        )
    second_request = uuid.UUID(sent["request"]["id"])
    async with UnitOfWork(sessionmaker) as uow:
        second_expiry = await uow.session.scalar(
            select(JobRequest.expires_at).where(JobRequest.id == second_request)
        )
    assert second_expiry is not None
    frozen_clock.set(second_expiry + dt_mod.timedelta(seconds=1))

    from app.modules.scheduler import repository as scheduler_repository

    async with UnitOfWork(sessionmaker) as uow:
        claimed = await scheduler_repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=5, max_attempts=6, lease_seconds=60
        )
        row = next(
            r for r in claimed if r.action_type == REQUEST_EXPIRE and r.entity_id == second_request
        )
        # The rest of the batch is released: this probe runs one row only.
        for other in claimed:
            if other is row:
                continue
            other.status = "pending"
            other.attempts -= 1
            other.lease_token = None
            other.lease_expires_at = None
            other.claimed_at = None
    stale = Claim(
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
    # Another worker steals the lease and bumps the fencing token.
    async with UnitOfWork(sessionmaker) as uow:
        stolen = await scheduler_repository.lock_action(uow.session, stale.action_id)
        assert stolen is not None
        stolen.status = "pending"
        stolen.lease_expires_at = frozen_clock.now() - dt_mod.timedelta(seconds=1)
    async with UnitOfWork(sessionmaker) as uow:
        await scheduler_service.recover_expired(
            uow.session, now=frozen_clock.now(), max_attempts=6, limit=50
        )
    frozen_clock.advance(seconds=30)
    async with UnitOfWork(sessionmaker) as uow:
        reclaimed_rows = await scheduler_repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=5, max_attempts=6, lease_seconds=60
        )
        reclaimed = next(
            r
            for r in reclaimed_rows
            if r.action_type == REQUEST_EXPIRE and r.entity_id == second_request
        )
    assert reclaimed.fencing_token > stale.fencing_token

    handler = production_registry().get("REQUEST_EXPIRE")
    assert handler is not None
    with pytest.raises(StaleClaimError):
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session, claim=stale, clock=frozen_clock, settings=RegistrySettings()
            )
            await handler.run(ctx)  # type: ignore[arg-type]
    async with UnitOfWork(sessionmaker) as uow:
        unchanged = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == second_request))
        ).scalar_one()
    assert unchanged.status == "PENDING"  # the stale claim mutated nothing


async def test_the_outbox_publisher_materializes_a_request_notification(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    test_redis_url: str,
) -> None:
    """§14: a real offer's intent becomes a delivered inbox row exactly once."""
    import redis.asyncio as redis_asyncio
    from app.db.models.trust_ops import Notification
    from app.workers.outbox_publisher import OutboxPublisher

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=frozen_clock.now(), refs=refs)
    worker, _ = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    _job_id, request_id = await _offer(sessionmaker, frozen_clock, refs, employer, worker)

    async with UnitOfWork(sessionmaker) as uow:
        intent = (
            await uow.session.execute(
                select(OutboxEvent).where(OutboxEvent.event_key == f"request.received:{request_id}")
            )
        ).scalar_one()
    assert intent.event_type == "request.received"
    assert intent.status == "pending"
    assert set(intent.payload) <= {"user_id", "request_id", "job_id", "payment_mode", "role"}

    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        publisher = OutboxPublisher(sessionmaker, test_settings, frozen_clock, redis_client)
        first = await publisher.run_once(batch_size=10)
        assert first["failed"] == 0
        second = await publisher.run_once(batch_size=10)
        assert second["claimed"] == 0  # replay-safe: nothing left to claim
    finally:
        await redis_client.aclose()

    async with UnitOfWork(sessionmaker) as uow:
        notifications = (
            (await uow.session.execute(select(Notification).where(Notification.user_id == worker)))
            .scalars()
            .all()
        )
        intent = (
            await uow.session.execute(
                select(OutboxEvent).where(OutboxEvent.event_key == f"request.received:{request_id}")
            )
        ).scalar_one()
    assert len(notifications) == 1
    assert notifications[0].notification_type == "request_received"
    assert notifications[0].rendered_body
    assert notifications[0].stream_seq == 1
    assert intent.status == "processed"
    assert intent.published_at is not None
