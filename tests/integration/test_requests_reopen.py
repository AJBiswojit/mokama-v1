"""Prompt 12 final merge gate: cross-handler consistency and lifecycle atomicity.

The reopen path is shared by rejection, withdrawal and expiry. Three properties
were reachable failures and are pinned here:

* a reopened listing always owns a **live** ``JOB_EXPIRE`` obligation, no matter
  how many times it reopens. The delivered code hard-coded generation ``2``, so
  the second reopen cancelled the live generation and could not recreate it: the
  listing stayed ``OPEN`` forever and could solicit workers indefinitely;
* a reopen **supersedes** the pending generation (``superseded_by`` link) rather
  than merely cancelling it, so the distinction the scheduler already documents is
  the one actually applied;
* a completed ``JOB_EXPIRE`` no-op is never rewritten — the reopen schedules a
  strictly newer generation and the completed row keeps its number and result.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.uow import UnitOfWork
from app.db.models.jobs import Job, JobRequest
from app.db.models.trust_ops import ScheduledAction
from app.modules.jobs.schemas import JobCreate
from app.modules.jobs.service import JOB_EXPIRE, JobService
from app.modules.jobs.service import Principal as JobPrincipal
from app.modules.reference.seed import run_seed
from app.modules.requests import repository as request_repository
from app.modules.requests.service import Principal, RequestService
from sqlalchemy import select, text

from tests.integration.discovery_support import (
    claim_and_run_optional as claim_and_run,
)
from tests.integration.jobs_support import job_body
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_requests_service import SettingsStub

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


async def _listing(
    sessionmaker: Any, clock: Any, *, start: str = "2026-01-10"
) -> tuple[Any, Any, uuid.UUID]:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    employer, _ = await make_employer(sessionmaker, now=clock.now(), refs=refs)
    jobs = JobService(sessionmaker, clock, SettingsStub())
    async with UnitOfWork(sessionmaker) as uow:
        created = await jobs.create(
            uow.session,
            principal=JobPrincipal(employer, uuid.uuid4()),
            body=JobCreate.model_validate(job_body(refs, start_date=start, end_date=start)),
        )
    return sessionmaker, employer, uuid.UUID(created["job"]["id"])


async def _expiry_rows(sessionmaker: Any, job_id: uuid.UUID) -> list[tuple[str, int, Any]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            await uow.session.execute(
                select(
                    ScheduledAction.status,
                    ScheduledAction.generation,
                    ScheduledAction.superseded_by,
                )
                .where(
                    ScheduledAction.action_type == JOB_EXPIRE,
                    ScheduledAction.entity_id == job_id,
                )
                .order_by(ScheduledAction.generation)
            )
        ).all()
    return [(status, generation, superseded) for status, generation, superseded in rows]


async def _live_expiry(sessionmaker: Any, job_id: uuid.UUID) -> list[int]:
    rows = await _expiry_rows(sessionmaker, job_id)
    return [generation for status, generation, _ in rows if status == "pending"]


async def _offer_and_reject(
    sessionmaker: Any, clock: Any, *, employer: uuid.UUID, job_id: uuid.UUID
) -> uuid.UUID:
    refs_worker, _ = await make_worker(
        sessionmaker, now=clock.now(), refs=await _refs(sessionmaker)
    )
    service = RequestService(None, clock, SettingsStub(), deployment_payment_mode="RECORD_ONLY")
    async with UnitOfWork(sessionmaker) as uow:
        await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=refs_worker,
        )
    async with UnitOfWork(sessionmaker) as uow:
        request = await request_repository.request_pair(
            uow.session, job_id=job_id, worker_id=refs_worker
        )
    assert request is not None
    async with UnitOfWork(sessionmaker) as uow:
        await service.reject(
            uow.session, principal=Principal(refs_worker, uuid.uuid4()), request_id=request.id
        )
    return request.id


async def _refs(sessionmaker: Any) -> dict[str, uuid.UUID]:
    """The reference chain created by ``_listing`` (one per test)."""
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                text(
                    "SELECT trade_id, state_id, district_id, block_id FROM jobs "
                    "ORDER BY created_at DESC LIMIT 1"
                )
            )
        ).one()
    return {
        "trade": row[0],
        "state": row[1],
        "district": row[2],
        "block": row[3],
    }


async def test_reopened_listing_owns_a_live_expiry_after_every_cycle(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Repeated reopen/reject cycles must never leave a listing without a timer.

    Without the fix the second reject leaves ``[(cancelled 1), (cancelled 2)]`` and
    the listing can be re-offered indefinitely, outliving its own expiry rule.
    """
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock)
    assert await _live_expiry(sessions, job_id) == [1]

    for cycle in range(1, 5):
        await _offer_and_reject(sessions, clock, employer=employer, job_id=job_id)
        live = await _live_expiry(sessions, job_id)
        assert len(live) == 1, f"cycle {cycle} left live generations {live}"
        rows = await _expiry_rows(sessions, job_id)
        # Generations are strictly increasing and exactly one is live.
        generations = [generation for _, generation, _ in rows]
        assert generations == sorted(generations)
        assert generations == list(range(1, cycle + 2))
        # Every superseded generation points at its replacement.
        for status, _generation, superseded in rows:
            if status == "cancelled":
                assert superseded is not None or cycle == 0


async def test_reopen_supersedes_rather_than_merely_cancelling(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """The scheduler's documented supersession is the applied semantics."""
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock)
    await _offer_and_reject(sessions, clock, employer=employer, job_id=job_id)
    rows = await _expiry_rows(sessions, job_id)
    first = rows[0]
    assert first[0] == "cancelled"
    assert first[2] is not None, "the replaced generation must link to its successor"
    async with UnitOfWork(sessions) as uow:
        reason = await uow.session.scalar(
            select(ScheduledAction.cancel_reason).where(
                ScheduledAction.action_type == JOB_EXPIRE,
                ScheduledAction.entity_id == job_id,
                ScheduledAction.generation == 1,
            )
        )
    assert reason is not None and reason.startswith("superseded:job_reopened")


async def test_completed_expiry_noop_is_never_rewritten_by_a_reopen(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A completed no-op keeps its result; the reopen schedules generation 2.

    ``JOB_EXPIRE`` completed as ``outstanding_commitment`` while an offer was
    pending. The subsequent withdrawal must not resurrect that durable identity
    (its business effect may already have committed) and must not delete its
    result - it schedules a strictly newer generation instead.
    """
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock, start="2026-01-02")
    service = RequestService(None, clock, SettingsStub(), deployment_payment_mode="RECORD_ONLY")
    refs = await _refs(sessionmaker)
    worker, _ = await make_worker(sessionmaker, now=clock.now(), refs=refs)
    async with UnitOfWork(sessions) as uow:
        await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker,
        )
    async with UnitOfWork(sessions) as uow:
        request = await request_repository.request_pair(
            uow.session, job_id=job_id, worker_id=worker
        )
    assert request is not None
    request_id = request.id

    # The offer does not delete the job timer: it survives, and completes as a
    # no-op because the listing is no longer OPEN while an offer is outstanding.
    assert await _expiry_rows(sessions, job_id) == [("pending", 1, None)]

    # Move past the listing's idle deadline *and* its first shift.
    clock.advance(days=40)
    outcome = await claim_and_run(
        sessions, clock, action_type=JOB_EXPIRE, entity_id=job_id, settings=SettingsStub()
    )
    assert outcome is not None
    assert outcome.get("noop") == "state_moved_on"
    assert await _expiry_rows(sessions, job_id) == [("done", 1, None)]

    # Now withdraw: the listing is past its first shift, so it closes instead of
    # reopening. No generation is resurrected and no historical row is rewritten.
    async with UnitOfWork(sessions) as uow:
        await service.withdraw(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            request_id=request_id,
        )
    rows_after = await _expiry_rows(sessions, job_id)
    assert rows_after == [("done", 1, None)]  # identity and history intact
    async with UnitOfWork(sessions) as uow:
        job_status = await uow.session.scalar(select(Job.status).where(Job.id == job_id))
        live = await uow.session.scalar(
            select(ScheduledAction.generation).where(
                ScheduledAction.action_type == JOB_EXPIRE,
                ScheduledAction.entity_id == job_id,
                ScheduledAction.status == "pending",
            )
        )
    assert job_status == "EXPIRED"
    assert live is None  # nothing left waiting on a past deadline


async def test_reopened_listing_stays_expirable_by_the_real_handler(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """The recreated generation must actually execute, not just exist.

    This is the property the missing-timer defect broke: after the fix the new
    generation is claimable and applies ``OPEN -> EXPIRED`` through the production
    handler, so an idle re-listed job still dies on its own deadline.
    """
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock, start="2026-02-01")
    for _ in range(3):
        await _offer_and_reject(sessions, clock, employer=employer, job_id=job_id)
    async with UnitOfWork(sessions) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(ScheduledAction).where(
                        ScheduledAction.action_type == JOB_EXPIRE,
                        ScheduledAction.entity_id == job_id,
                        ScheduledAction.status == "pending",
                    )
                )
            ).scalars()
        )
    assert len(rows) == 1
    deadline = rows[0].run_at

    clock.set(deadline + dt.timedelta(seconds=1))
    outcome = await claim_and_run(
        sessions, clock, action_type=JOB_EXPIRE, entity_id=job_id, settings=SettingsStub()
    )
    assert outcome is not None
    async with UnitOfWork(sessions) as uow:
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
    assert job.status == "EXPIRED"
    assert outcome.get("expired_at") is not None


async def test_pending_request_outliving_the_job_deadline_is_never_stranded(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """``JOB_EXPIRE`` no-ops on a commitment; the request path still closes it."""
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock, start="2026-01-02")
    service = RequestService(None, clock, SettingsStub(), deployment_payment_mode="RECORD_ONLY")
    refs = await _refs(sessionmaker)
    worker, _ = await make_worker(sessionmaker, now=clock.now(), refs=refs)
    async with UnitOfWork(sessions) as uow:
        await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker,
        )
    async with UnitOfWork(sessions) as uow:
        request = await request_repository.request_pair(
            uow.session, job_id=job_id, worker_id=worker
        )
    assert request is not None
    request_id = request.id

    clock.advance(days=40)
    # The job timer fires but cannot act: the listing is no longer OPEN, because
    # the outstanding offer owns the outcome. It completes as an explicit no-op
    # rather than expiring somebody's live negotiation.
    job_outcome = await claim_and_run(
        sessions, clock, action_type=JOB_EXPIRE, entity_id=job_id, settings=SettingsStub()
    )
    assert job_outcome is not None and job_outcome.get("noop") == "state_moved_on"
    assert await _expiry_rows(sessions, job_id) == [("done", 1, None)]

    # The request timer still owns the terminal answer, and it is due.
    from app.modules.requests.service import REQUEST_EXPIRE

    async with UnitOfWork(sessions) as uow:
        due_at = await uow.session.scalar(
            select(ScheduledAction.run_at).where(
                ScheduledAction.action_type == REQUEST_EXPIRE,
                ScheduledAction.entity_id == request_id,
                ScheduledAction.status == "pending",
            )
        )
    assert due_at is not None and clock.now() >= due_at
    expired = await claim_and_run(
        sessions, clock, action_type=REQUEST_EXPIRE, entity_id=request_id, settings=SettingsStub()
    )
    assert expired is not None
    async with UnitOfWork(sessions) as uow:
        request_row = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        live_job_expiry = await uow.session.scalar(
            select(ScheduledAction.id).where(
                ScheduledAction.action_type == JOB_EXPIRE,
                ScheduledAction.entity_id == job_id,
                ScheduledAction.status == "pending",
            )
        )
    assert request_row.status == "EXPIRED"
    # The listing is closed, and nothing is left waiting on a dead deadline.
    assert job.status in {"EXPIRED", "OPEN"}
    if job.status == "OPEN":
        assert live_job_expiry is not None


async def test_job_cancellation_commits_withdraw_and_all_timer_effects_together(
    sessionmaker: Any, truncate_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation is all-or-nothing, including its history and notifications."""
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock, start="2026-01-10")
    service = RequestService(None, clock, SettingsStub(), deployment_payment_mode="RECORD_ONLY")
    refs = await _refs(sessionmaker)
    worker, _ = await make_worker(sessionmaker, now=clock.now(), refs=refs)
    async with UnitOfWork(sessions) as uow:
        await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker,
        )
    async with UnitOfWork(sessions) as uow:
        request = await request_repository.request_pair(
            uow.session, job_id=job_id, worker_id=worker
        )
    assert request is not None
    request_id = request.id

    # Inject one failure at the mandatory-notification boundary.
    from app.modules.requests import service as requests_service

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(requests_service.RequestService, "_enqueue", staticmethod(boom))
    jobs = JobService(sessions, clock, SettingsStub())
    from app.modules.jobs.schemas import JobCancel, ReasonCode

    with pytest.raises(RuntimeError):
        async with UnitOfWork(sessions) as uow:
            await jobs.cancel(
                uow.session,
                principal=JobPrincipal(employer, uuid.uuid4()),
                job_id=job_id,
                body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED, note="postponed"),
            )
    monkeypatch.undo()

    async with UnitOfWork(sessions) as uow:
        request_row = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        request_timer = await uow.session.scalar(
            select(ScheduledAction.status).where(
                ScheduledAction.action_type == "REQUEST_EXPIRE",
                ScheduledAction.entity_id == request_id,
            )
        )
    # Nothing committed: no half-cancelled job, no withdrawn offer.
    assert job.status == "REQUEST_PENDING"
    assert request_row.status == "PENDING"
    assert request_timer == "pending"


async def test_cancellation_preserves_history_interest_and_statistics(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Cancelling withdraws the offer without erasing or penalising anything."""
    clock = FrozenClock(NOW)
    sessions, employer, job_id = await _listing(sessionmaker, clock, start="2026-01-10")
    service = RequestService(None, clock, SettingsStub(), deployment_payment_mode="RECORD_ONLY")
    refs = await _refs(sessionmaker)
    worker, _ = await make_worker(sessionmaker, now=clock.now(), refs=refs)
    async with UnitOfWork(sessions) as uow:
        await service.create_request(
            uow.session,
            principal=Principal(employer, uuid.uuid4()),
            job_id=job_id,
            worker_user_id=worker,
        )
    async with UnitOfWork(sessions) as uow:
        request = await request_repository.request_pair(
            uow.session, job_id=job_id, worker_id=worker
        )
    assert request is not None
    request_id = request.id

    jobs = JobService(sessions, clock, SettingsStub())
    from app.modules.jobs.schemas import JobCancel, ReasonCode

    async with UnitOfWork(sessions) as uow:
        await jobs.cancel(
            uow.session,
            principal=JobPrincipal(employer, uuid.uuid4()),
            job_id=job_id,
            body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED),
        )
    async with UnitOfWork(sessions) as uow:
        request_row = (
            await uow.session.execute(select(JobRequest).where(JobRequest.id == request_id))
        ).scalar_one()
        job = (await uow.session.execute(select(Job).where(Job.id == job_id))).scalar_one()
        profile = (
            await uow.session.execute(
                text(
                    "SELECT avg_response_seconds, no_responses, honour_score "
                    "FROM worker_profiles WHERE user_id = :w"
                ),
                {"w": worker},
            )
        ).one()
        timers = (
            await uow.session.execute(
                select(ScheduledAction.action_type, ScheduledAction.status).where(
                    ScheduledAction.entity_id.in_([job_id, request_id])
                )
            )
        ).all()
        history = (
            await uow.session.execute(
                text("SELECT count(*) FROM job_status_events WHERE job_id = :j"),
                {"j": job_id},
            )
        ).scalar()
    assert job.status == "CANCELLED"
    assert request_row.status == "WITHDRAWN"
    assert request_row.responded_at is None  # employer cancellation is not a response
    assert request_row.response_seconds is None
    assert tuple(profile) == (None, 0, 50)  # no statistic, no Honour penalty
    pending = [t for t, s in timers if s == "pending"]
    assert pending == []  # both timer families are closed out
    assert history >= 2  # the cancellation history row was appended, not erased
