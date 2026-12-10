"""``JOB_EXPIRE`` handler behaviour on real PostgreSQL (Prompt 10, Part E2).

The handler is executed through the same Mode A shape the engine uses: claim the
action row, then run the handler inside one caller-owned transaction and complete
the claim. Nothing is mocked; the fence, the business row lock, the history row
and the outbox intent are all real.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.trust_ops import OutboxEvent, ScheduledAction
from app.modules.jobs.expiry import job_expire
from app.modules.reference.seed import run_seed
from app.modules.scheduler import repository as scheduler_repository
from app.modules.scheduler import service as scheduler_service
from app.modules.scheduler.contracts import Claim, HandlerContext, StaleClaimError
from app.modules.scheduler.handlers import production_registry
from sqlalchemy import select, text

from tests.integration.jobs_support import (
    add_auth_session,
    app_settings,
    client_for,
    headers,
    job_body,
    make_employer,
    reference_data,
)

pytestmark = pytest.mark.integration

CREATE = "/api/v1/jobs"


class _Settings:
    """Typed settings reader stand-in pinned to one idle interval.

    A real ``SettingsService`` is used by the engine wiring test; the handler
    contract only needs ``get(key)``.
    """

    def __init__(self, idle_days: int = 30) -> None:
        self.idle_days = idle_days

    async def get(self, key: str) -> Any:
        assert key == "JOB_IDLE_EXPIRY_DAYS"
        return self.idle_days


async def _created_job(
    sessionmaker: Any, refs: dict[str, uuid.UUID], settings: Settings, clock: Any, key: str
) -> tuple[str, uuid.UUID]:
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=clock)
    user, sess = await make_employer(sessionmaker, now=clock.now(), refs=refs)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs),
            headers={**headers(settings, user, sess, clock), "Idempotency-Key": key},
        )
    assert created.status_code == 201, created.text
    return created.json()["job"]["id"], user


async def _owner_session(
    sessionmaker: Any, job_id: str, *, now: dt.datetime
) -> tuple[uuid.UUID, uuid.UUID]:
    """The job's owner plus a fresh, currently-valid auth session for them.

    A new session is minted rather than reused because these tests advance the
    clock by weeks and the fixture session lives for one day: an expired session
    would produce a 401 that has nothing to do with job expiry.
    """
    async with UnitOfWork(sessionmaker) as uow:
        employer_id = (
            await uow.session.execute(select(Job.employer_id).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one()
    session_id = uuid.uuid4()
    await add_auth_session(sessionmaker, employer_id, session_id, now)
    return employer_id, session_id


def _payload(action: ScheduledAction) -> dict[str, Any]:
    """The typed payload of an action row (never ``None`` for ``JOB_EXPIRE``)."""
    payload: dict[str, Any] = action.payload or {}
    return payload


async def _claim_at(sessionmaker: Any, job_id: str, clock: Any) -> tuple[Claim, dt.datetime]:
    """Move the clock to the scheduled instant, then claim like the engine does."""
    action = await _action(sessionmaker, job_id)
    due = dt.datetime.fromisoformat(str(_payload(action)["deadline"]))
    clock.set(due)
    return await _claim(sessionmaker, job_id, clock), due


async def _claim(sessionmaker: Any, job_id: str, clock: Any, *, lease_seconds: int = 60) -> Claim:
    """Claim the due ``JOB_EXPIRE`` action exactly as the engine does."""
    entity_id = uuid.UUID(job_id)
    async with UnitOfWork(sessionmaker) as uow:
        rows = await scheduler_repository.claim_due(
            uow.session, now=clock.now(), limit=5, max_attempts=5, lease_seconds=lease_seconds
        )
    row = next(r for r in rows if r.entity_id == entity_id)
    return Claim(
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


async def _run_handler(
    sessionmaker: Any, claim: Claim, clock: Any, *, settings: Any = None
) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        ctx = HandlerContext(
            session=uow.session, claim=claim, clock=clock, settings=settings or _Settings()
        )
        result = await job_expire(ctx)
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler_service.complete_locked(fenced, result=result, now=clock.now())
        outcome: dict[str, Any] = dict(result.result or {})
    return outcome


async def _job(sessionmaker: Any, job_id: str) -> Job:
    async with UnitOfWork(sessionmaker) as uow:
        row: Job = (
            await uow.session.execute(select(Job).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one()
    return row


async def _events(sessionmaker: Any, job_id: str) -> list[JobStatusEvent]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(JobStatusEvent)
                    .where(JobStatusEvent.job_id == uuid.UUID(job_id))
                    .order_by(JobStatusEvent.created_at, JobStatusEvent.id)
                )
            ).scalars()
        )
    return rows


async def _job_outbox(sessionmaker: Any, job_id: str) -> list[OutboxEvent]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_key.like(f"job.expired:{job_id}:%"))
                )
            ).scalars()
        )
    return rows


async def _all_actions(sessionmaker: Any, job_id: str) -> list[ScheduledAction]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(ScheduledAction)
                    .where(
                        ScheduledAction.entity_id == uuid.UUID(job_id),
                        ScheduledAction.action_type == "JOB_EXPIRE",
                    )
                    .order_by(ScheduledAction.generation)
                )
            ).scalars()
        )
    return rows


async def _action(sessionmaker: Any, job_id: str) -> ScheduledAction:
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
            (
                await uow.session.execute(
                    select(ScheduledAction)
                    .where(
                        ScheduledAction.entity_id == uuid.UUID(job_id),
                        ScheduledAction.action_type == "JOB_EXPIRE",
                    )
                    .order_by(ScheduledAction.generation)
                )
            ).scalars()
        )
    latest: ScheduledAction = rows[-1]
    return latest


async def test_expiry_transitions_open_to_expired_with_history_and_outbox(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """The start-date bound fires: the job expires, history and outbox are atomic."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, employer = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "expire-create-1"
    )

    # The action is only claimable at its scheduled instant; advance to it, claim
    # exactly as the engine does, then run one second past the deadline.
    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result["job_id"] == job_id

    job = await _job(sessionmaker, job_id)
    assert job.status == "EXPIRED"
    assert job.version == 2
    events = await _events(sessionmaker, job_id)
    expiry_event = next(e for e in events if e.to_status == "EXPIRED")
    assert expiry_event.from_status == "OPEN"
    assert expiry_event.actor_type == "system"
    assert expiry_event.actor_id is None
    assert expiry_event.occurrence_key == f"job:{job_id}:expire:v2"

    outbox = await _job_outbox(sessionmaker, job_id)
    assert len(outbox) == 1
    assert outbox[0].event_type == "job.expired"
    assert outbox[0].payload["origin"] == "expiry"
    assert outbox[0].payload["user_id"] == str(employer)
    assert outbox[0].payload["job_id"] == job_id

    # The action itself is completed, not merely run.
    assert (await _action(sessionmaker, job_id)).status == "done"


async def test_deadline_not_reached_is_a_safe_noop(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "expire-create-2")
    # Claim at the due instant (the only moment a real worker can get the row),
    # then execute with a clock one second *earlier*: the handler must revalidate
    # ``now >= deadline`` rather than trust the action's run_at.
    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    frozen_clock.set(due - dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result["noop"] == "deadline_not_reached"
    assert (await _job(sessionmaker, job_id)).status == "OPEN"
    assert [e.to_status for e in await _events(sessionmaker, job_id)] == ["OPEN"]


async def test_cancelled_job_is_a_noop_and_cancel_removed_the_action(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A cancelled job can never be expired; the action was cancelled in-transaction."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "expire-create-3")
    action_before = await _action(sessionmaker, job_id)
    due = dt.datetime.fromisoformat(str(_payload(action_before)["deadline"]))

    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    employer_id, owner_session = await _owner_session(sessionmaker, job_id, now=frozen_clock.now())
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        cancelled = await client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            json={"reason_code": "entered_in_error"},
            headers={
                **headers(settings, employer_id, owner_session, frozen_clock),
                "Idempotency-Key": "expire-cancel-1",
            },
        )
    assert cancelled.status_code == 200, cancelled.text
    assert (await _action(sessionmaker, job_id)).status == "cancelled"

    frozen_clock.set(due + dt.timedelta(days=1))
    # Nothing is claimable, so the engine would simply do nothing at all.
    async with UnitOfWork(sessionmaker) as uow:
        claimable = await scheduler_repository.claim_due(
            uow.session, now=frozen_clock.now(), limit=5, max_attempts=5, lease_seconds=60
        )
    assert [c.entity_id for c in claimable] == []
    assert (await _job(sessionmaker, job_id)).status == "CANCELLED"
    assert sorted(e.to_status for e in await _events(sessionmaker, job_id)) == [
        "CANCELLED",
        "OPEN",
    ]
    assert await _job_outbox(sessionmaker, job_id) == []


async def test_stale_generation_cannot_expire_after_an_edit(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A worker holding a claim from before an edit cannot commit an expiry."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "expire-create-4")
    # A worker claims generation 1 at its deadline...
    first, due = await _claim_at(sessionmaker, job_id, frozen_clock)

    # ...and while it is in flight the employer makes a substantive edit, which
    # supersedes that generation and schedules a new one.
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    # The access token is minted for the current instant (short TTL by design),
    # so the edit is issued after the clock has advanced to the deadline.
    frozen_clock.set(due - dt.timedelta(seconds=1))
    employer_id, session_row = await _owner_session(sessionmaker, job_id, now=frozen_clock.now())
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        edited = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Superseded expiry attempt job"},
            headers={
                **headers(settings, employer_id, session_row, frozen_clock),
                "Idempotency-Key": "expire-edit-1",
            },
        )
    assert edited.status_code == 200, edited.text

    # The claimed generation was cancelled in the edit's transaction and a new
    # generation was scheduled, so the job keeps exactly one live deadline...
    actions = await _all_actions(sessionmaker, job_id)
    assert [a.status for a in actions] == ["cancelled", "pending"]
    assert actions[1].generation == actions[0].generation + 1

    # ...and the stale worker's fence rejects it before any business write.
    frozen_clock.set(due + dt.timedelta(seconds=1))
    with pytest.raises(StaleClaimError):
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session, claim=first, clock=frozen_clock, settings=_Settings()
            )
            await job_expire(ctx)

    job = await _job(sessionmaker, job_id)
    assert job.status == "OPEN"
    assert job.version == 2  # only the edit bumped it
    assert [e.to_status for e in await _events(sessionmaker, job_id)] == ["OPEN", "OPEN"]
    assert await _job_outbox(sessionmaker, job_id) == []


async def test_outstanding_commitment_is_never_expired(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A pending request owned by Prompt 11 is somebody's live obligation."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, employer = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "expire-create-5"
    )
    worker = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            __import__("app.db.models.identity", fromlist=["User"]).User(
                id=worker, phone_e164="+919900000001", phone_verified_at=frozen_clock.now()
            )
        )
        await uow.session.flush()
        await uow.session.execute(
            text(
                "INSERT INTO job_requests (job_id, worker_id, employer_id, status, sent_at, "
                "expires_at, source) VALUES (:job, :worker, :employer, 'PENDING', :now, "
                ":expires, 'employer_search')"
            ),
            {
                "job": job_id,
                "worker": str(worker),
                "employer": str(employer),
                "now": frozen_clock.now(),
                "expires": frozen_clock.now() + dt.timedelta(minutes=10),
            },
        )
    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result["noop"] == "outstanding_commitment"
    assert (await _job(sessionmaker, job_id)).status == "OPEN"
    assert await _job_outbox(sessionmaker, job_id) == []


async def test_idle_bound_refreshed_by_a_substantive_edit(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """The idle deadline moves with qualifying activity, and the payload says so."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, employer = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "expire-create-6"
    )
    before = await _action(sessionmaker, job_id)

    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    employer, session_row = await _owner_session(sessionmaker, job_id, now=frozen_clock.now())
    frozen_clock.advance(seconds=3600)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        edited = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "wage_per_day_paise": 70000},
            headers={
                **headers(settings, employer, session_row, frozen_clock),
                "Idempotency-Key": "expire-edit-2",
            },
        )
    assert edited.status_code == 200, edited.text

    after = await _action(sessionmaker, job_id)
    assert after.generation == before.generation + 1
    assert _payload(after)["deadline"] > _payload(before)["deadline"]
    assert _payload(after)["activity_anchor"] != _payload(before)["activity_anchor"]


async def test_noop_edit_does_not_move_the_deadline(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A no-op edit is not qualifying activity: no generation, no deadline change."""
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, employer = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "expire-create-7"
    )
    before = await _action(sessionmaker, job_id)
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    employer, session_row = await _owner_session(sessionmaker, job_id, now=frozen_clock.now())
    frozen_clock.advance(seconds=600)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        noop = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "title": "Boundary wall repair"},
            headers={
                **headers(settings, employer, session_row, frozen_clock),
                "Idempotency-Key": "expire-edit-3",
            },
        )
    assert noop.status_code == 200
    assert noop.json()["changed_fields"] == []
    after = await _action(sessionmaker, job_id)
    assert after.id == before.id
    assert after.generation == before.generation
    assert _payload(after)["deadline"] == _payload(before)["deadline"]


async def test_production_registry_exposes_the_expiry_handler() -> None:
    registry = production_registry()
    handler = registry.get("JOB_EXPIRE")
    assert handler is not None
    assert handler.action_type == "JOB_EXPIRE"
    # The registry handler is the real one, not a stub.
    assert handler.run is job_expire
