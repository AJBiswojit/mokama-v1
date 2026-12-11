"""``JOB_EXPIRE`` handler behaviour on real PostgreSQL (Prompt 10, Part E2).

The handler is executed through the same Mode A shape the engine uses: claim the
action row, then run the handler inside one caller-owned transaction and complete
the claim. Nothing is mocked; the fence, the business row lock, the history row
and the outbox intent are all real.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.trust_ops import Notification, OutboxEvent, ScheduledAction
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
    sessionmaker: Any,
    refs: dict[str, uuid.UUID],
    settings: Settings,
    clock: Any,
    key: str,
    **body_overrides: Any,
) -> tuple[str, uuid.UUID]:
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=clock)
    user, sess = await make_employer(sessionmaker, now=clock.now(), refs=refs)
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        created = await client.post(
            CREATE,
            json=job_body(refs, **body_overrides),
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
    row = next(r for r in rows if r.entity_id == entity_id and r.action_type == "JOB_EXPIRE")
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


# ---------------------------------------------------------------------------
# Independent expiry-boundary protection (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_substantive_edit_refreshes_activity_but_not_past_the_start_date_bound(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """The inactivity anchor may move; the earlier start-date bound stays authoritative.

    Created 2026-01-01 for a 2026-01-05 start, the authoritative deadline is the
    exact next local midnight (2026-01-05T18:30Z == 2026-01-06T00:00+05:30) -
    not ``created_at + 30 days``. A substantive edit on 2026-01-04 refreshes
    ``last_activity_at`` (idle bound would move to 2026-02-03), but ``min()``
    keeps the start-date boundary: the superseding generation runs at exactly
    the same instant, exactly one active expiry action exists, and the job
    expires at that boundary. FrozenClock and exact boundary assertions
    throughout; the existing supersession chain behaviour is preserved.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "bound-create-1", start_date="2026-01-05"
    )
    boundary = dt.datetime(2026, 1, 5, 18, 30, tzinfo=dt.UTC)
    before = await _action(sessionmaker, job_id)
    assert dt.datetime.fromisoformat(str(_payload(before)["deadline"])) == boundary

    frozen_clock.set(dt.datetime(2026, 1, 4, 6, 0, tzinfo=dt.UTC))
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    employer_id, session_row = await _owner_session(sessionmaker, job_id, now=frozen_clock.now())
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        edited = await client.patch(
            f"/api/v1/jobs/{job_id}",
            json={"expected_version": 1, "wage_per_day_paise": 70000},
            headers={
                **headers(settings, employer_id, session_row, frozen_clock),
                "Idempotency-Key": "bound-edit-1",
            },
        )
    assert edited.status_code == 200, edited.text

    job = await _job(sessionmaker, job_id)
    assert job.last_activity_at == dt.datetime(2026, 1, 4, 6, 0, tzinfo=dt.UTC)
    after = await _action(sessionmaker, job_id)
    assert after.generation == before.generation + 1
    assert after.run_at == boundary  # not extended past the next local midnight
    assert after.original_run_at == boundary
    assert _payload(after)["deadline"] == boundary.isoformat()
    assert _payload(after)["activity_anchor"] == job.last_activity_at.isoformat()
    actions = await _all_actions(sessionmaker, job_id)
    assert [a.status for a in actions] == ["cancelled", "pending"]  # one live timer

    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    assert due == boundary
    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result["job_id"] == job_id
    assert (await _job(sessionmaker, job_id)).status == "EXPIRED"


# ---------------------------------------------------------------------------
# Scheduler no-op branches (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------
#
# Every in-app deadline change supersedes the timer (see the lost-timer
# regression ``test_stale_generation_cannot_expire_after_an_edit``, which is
# deliberately not recreated here). The three regressions below exercise the
# remaining safe no-op branches through real registered handler execution: the
# states are constructed with guarded owner SQL because no current application
# path can leave them behind, and each is a documented forward dependency.


async def test_obsolete_action_for_a_missing_job_is_a_safe_noop(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """An obsolete ``JOB_EXPIRE`` whose job row is gone must do nothing at all.

    No application path deletes jobs, so the row is removed with owner SQL to
    construct the obsolete-action state. The claim itself is real and valid.
    Committed outcome: a ``job_missing`` no-op completion, zero expiry history
    events, zero ``job.expired`` intents, and a second, unrelated job's state
    and timer completely untouched.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_one, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "missing-1")
    frozen_clock.advance(seconds=86400)  # keep job_two's timer out of the first claim
    job_two, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "missing-2")

    claim, due = await _claim_at(sessionmaker, job_one, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("DELETE FROM job_status_events WHERE job_id = :j"), {"j": job_one}
        )
        await uow.session.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": job_one})

    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result == {"noop": "job_missing"}

    async with UnitOfWork(sessionmaker) as uow:
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.id == claim.action_id)
            )
        ).scalar_one()
    assert action.status == "done"
    assert dict(action.result or {}) == {"noop": "job_missing"}

    async with UnitOfWork(sessionmaker) as uow:
        expired_intents = await uow.session.scalar(
            text("SELECT count(*) FROM outbox_events WHERE event_type = 'job.expired'")
        )
    assert expired_intents == 0

    unrelated = await _job(sessionmaker, job_two)
    assert unrelated.status == "OPEN"
    assert unrelated.version == 1
    assert [e.to_status for e in await _events(sessionmaker, job_two)] == ["OPEN"]
    assert [a.status for a in await _all_actions(sessionmaker, job_two)] == ["pending"]


@pytest.mark.parametrize("changed_fact", ["start_date", "activity_anchor", "idle_policy"])
async def test_obsolete_action_with_a_stale_deadline_is_a_safe_noop(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    changed_fact: str,
) -> None:
    """A claim whose recorded facts no longer reproduce the live deadline must not expire.

    ``deadline_superseded`` is checked against all three authoritative inputs:
    the scheduled ``start_date``, the activity anchor and the live idle policy.
    Each case changes exactly one fact (guarded SQL for the row facts; the
    typed settings reader for an operator retune) and leaves the job otherwise
    untouched. Committed outcome: the safe no-op completes the obsolete action,
    the job row keeps its state and version, history holds only the creation
    row, and no false ``job.expired`` intent exists.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "stale-deadline-1")

    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    settings_reader: Any = _Settings()
    if changed_fact == "start_date":
        # the whole engagement moves together: the span CHECK stays valid
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text(
                    "UPDATE jobs SET start_date = start_date + 1, end_date = end_date + 1 "
                    "WHERE id = :j"
                ),
                {"j": job_id},
            )
    elif changed_fact == "activity_anchor":
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.execute(
                text(
                    "UPDATE jobs SET last_activity_at = last_activity_at "
                    "+ interval '5 days' WHERE id = :j"
                ),
                {"j": job_id},
            )
    else:  # idle_policy: the operator retuned JOB_IDLE_EXPIRY_DAYS after scheduling
        settings_reader = _Settings(idle_days=7)

    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock, settings=settings_reader)
    assert result == {"noop": "deadline_superseded"}

    job = await _job(sessionmaker, job_id)
    assert job.status == "OPEN"
    assert job.version == 1
    assert [e.to_status for e in await _events(sessionmaker, job_id)] == ["OPEN"]
    assert await _job_outbox(sessionmaker, job_id) == []
    async with UnitOfWork(sessionmaker) as uow:
        action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.id == claim.action_id)
            )
        ).scalar_one()
    assert action.status == "done"
    assert dict(action.result or {}) == {"noop": "deadline_superseded"}


async def test_moved_on_job_state_is_a_safe_noop(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """A job that left ``OPEN`` while the timer was live must not be expired.

    Constructed as the documented forward dependency: Prompt 11 moves ``OPEN``
    to ``REQUEST_PENDING`` through its own flow without coordinating the expiry
    action - exactly the state the ``state_moved_on`` guard defends. Committed
    outcome: the obsolete action completes as the safe no-op, the job row keeps
    the moved-on state and its version, history holds only the creation row, and
    no false expiry notification intent exists.
    """
    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "moved-on-1")

    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("UPDATE jobs SET status = 'REQUEST_PENDING' WHERE id = :j"), {"j": job_id}
        )

    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result == {"noop": "state_moved_on"}

    job = await _job(sessionmaker, job_id)
    assert job.status == "REQUEST_PENDING"
    assert job.version == 1
    assert [e.to_status for e in await _events(sessionmaker, job_id)] == ["OPEN"]
    assert await _job_outbox(sessionmaker, job_id) == []


# ---------------------------------------------------------------------------
# Atomic transaction failure injection (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_completion_persistence_failure_rolls_back_the_whole_expiry(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mode A is all-or-nothing through the completion-persistence boundary.

    The real scheduler engine runs the real registered ``JOB_EXPIRE`` handler;
    only ``complete_locked`` - the existing completion persistence boundary -
    fails once, injected. Committed evidence after the failed tick: the job is
    still ``OPEN`` at v1, no expiry history event committed, no expiry outbox
    intent committed, and the action is a recoverable retry (the attempt is
    burned, a retry is scheduled) under the approved failure contract. The next
    tick commits the expiry exactly once.
    """
    from app.modules.scheduler import service as scheduler_service
    from app.modules.scheduler.contracts import RetryableInfraError
    from app.workers.scheduler_loop import SchedulerEngine

    from tests.integration.test_scheduler_runtime_permissions import _FakeRedis

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "compl-fail-1")
    action_before = await _action(sessionmaker, job_id)
    due = dt.datetime.fromisoformat(str(_payload(action_before)["deadline"]))
    frozen_clock.set(due + dt.timedelta(seconds=1))

    real_complete = scheduler_service.complete_locked
    armed = {"on": True}
    our_action_id = action_before.id

    async def flaky_complete(fenced: Any, **kwargs: Any) -> None:
        # Targeted at this job's completion boundary: a real tick also executes
        # other due actions (per-day expanders), whose completions must succeed.
        if armed["on"] and fenced.id == our_action_id:
            armed["on"] = False
            raise RetryableInfraError("injected completion persistence failure")
        await real_complete(fenced, **kwargs)

    monkeypatch.setattr(scheduler_service, "complete_locked", flaky_complete)

    engine = SchedulerEngine(
        sessionmaker,
        test_settings,
        frozen_clock,
        _FakeRedis(),  # type: ignore[arg-type]
        production_registry(),
        settings_reader=_Settings(),
    )
    first = await engine.tick()
    assert first["executed"] >= 1  # the real handler ran and rolled back

    job = await _job(sessionmaker, job_id)
    assert job.status == "OPEN"
    assert job.version == 1
    assert [e.to_status for e in await _events(sessionmaker, job_id)] == ["OPEN"]
    assert await _job_outbox(sessionmaker, job_id) == []
    action = await _action(sessionmaker, job_id)
    assert action.status == "pending"
    assert action.attempts == 1
    assert (action.last_error or "").startswith("retryable_infra")

    frozen_clock.advance(seconds=3600)  # past the exact retry backoff
    await engine.tick()
    job = await _job(sessionmaker, job_id)
    assert job.status == "EXPIRED"
    assert job.version == 2
    assert len(await _events(sessionmaker, job_id)) == 2
    assert len(await _job_outbox(sessionmaker, job_id)) == 1
    assert (await _action(sessionmaker, job_id)).status == "done"


async def test_expiry_rolls_back_when_the_notification_intent_fails(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Settings,
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``job.expired`` outbox intent is mandatory for the expiry transition.

    Injected at the handler's intent-write boundary (the real ``OutboxEvent``
    constructor runs whenever the injection is disarmed). Committed evidence:
    the job stays ``OPEN`` at v1, history holds only the creation row and no
    outbox intent exists. The claim itself survives - it committed before
    execution - so a clean retry with the same claim inside its lease commits
    the expiry exactly once.
    """
    import app.modules.jobs.expiry as expiry_module
    from app.db.models.trust_ops import OutboxEvent

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_id, _ = await _created_job(sessionmaker, refs, settings, frozen_clock, "intent-fail-1")

    claim, due = await _claim_at(sessionmaker, job_id, frozen_clock)
    frozen_clock.set(due + dt.timedelta(seconds=1))

    real_outbox = OutboxEvent
    armed = {"on": True}

    def flaky_outbox(*args: Any, **kwargs: Any) -> Any:
        if armed["on"]:
            armed["on"] = False
            raise RuntimeError("injected notification-intent failure")
        return real_outbox(*args, **kwargs)

    monkeypatch.setattr(expiry_module, "OutboxEvent", flaky_outbox)

    with pytest.raises(RuntimeError, match="injected"):
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session, claim=claim, clock=frozen_clock, settings=_Settings()
            )
            await job_expire(ctx)

    job = await _job(sessionmaker, job_id)
    assert job.status == "OPEN"
    assert job.version == 1
    assert [e.to_status for e in await _events(sessionmaker, job_id)] == ["OPEN"]
    assert await _job_outbox(sessionmaker, job_id) == []

    # Recoverable under the approved failure contract: the same claim is still
    # current inside its lease, and the clean retry commits exactly once.
    async with UnitOfWork(sessionmaker) as uow:
        ctx = HandlerContext(
            session=uow.session, claim=claim, clock=frozen_clock, settings=_Settings()
        )
        result = await job_expire(ctx)
        fenced = ctx.fenced_row
        assert fenced is not None
        await scheduler_service.complete_locked(fenced, result=result, now=frozen_clock.now())

    job = await _job(sessionmaker, job_id)
    assert job.status == "EXPIRED"
    assert job.version == 2
    assert len(await _job_outbox(sessionmaker, job_id)) == 1
    assert (await _action(sessionmaker, job_id)).status == "done"


# ---------------------------------------------------------------------------
# Actual notification materialization (Prompt 10 evidence closure)
# ---------------------------------------------------------------------------


async def test_job_lifecycle_notifications_materialize_via_the_real_publisher(
    sessionmaker: Any, truncate_tables: None, test_settings: Settings, frozen_clock: Any
) -> None:
    """Real job intents materialize into the correct distinct notifications.

    A real employer cancellation and a real ``JOB_EXPIRE`` run produce their
    genuine outbox intents; the unmodified Prompt 07 ``OutboxPublisher`` turns
    them into exactly one ``job_cancelled`` and one ``job_expired`` notification
    with correct recipient ownership and distinct semantics. The typed
    parameters render through the existing localized catalogue (one recipient
    set to Odia), repeat processing never duplicates the logical notification,
    no unsupported ``job.created`` event exists, no premature worker-matching
    notification appears, and no provider delivery is falsely claimed.
    """
    from app.workers.outbox_publisher import OutboxPublisher

    from tests.integration.test_scheduler_runtime_permissions import _FakeRedis

    await run_seed(sessionmaker)
    refs = await reference_data(sessionmaker)
    settings = app_settings(test_settings)
    job_cancelled, employer_cancelled = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "mat-cancel-1"
    )
    job_expired, employer_expired = await _created_job(
        sessionmaker, refs, settings, frozen_clock, "mat-expire-1"
    )

    # Real employer cancellation through the HTTP API.
    app_ = __import__("app.main", fromlist=["create_app"]).create_app(settings, clock=frozen_clock)
    owner_id, owner_session = await _owner_session(
        sessionmaker, job_cancelled, now=frozen_clock.now()
    )
    async with app_.router.lifespan_context(app_), client_for(app_) as client:
        cancelled = await client.post(
            f"/api/v1/jobs/{job_cancelled}/cancel",
            json={"reason_code": "entered_in_error"},
            headers={
                **headers(settings, owner_id, owner_session, frozen_clock),
                "Idempotency-Key": "mat-cancel-run-1",
            },
        )
    assert cancelled.status_code == 200, cancelled.text

    # Real automatic expiry through the registered handler.
    claim, due = await _claim_at(sessionmaker, job_expired, frozen_clock)
    frozen_clock.set(due + dt.timedelta(seconds=1))
    result = await _run_handler(sessionmaker, claim, frozen_clock)
    assert result["job_id"] == job_expired

    # One recipient's catalogue renders in Odia.
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(
            text("UPDATE users SET language = 'or' WHERE id = :u"), {"u": str(employer_expired)}
        )

    publisher = OutboxPublisher(sessionmaker, settings, frozen_clock, _FakeRedis())  # type: ignore[arg-type]
    first = await publisher.run_once()
    assert first == {"claimed": 2, "processed": 2, "failed": 0}

    async with UnitOfWork(sessionmaker) as uow:
        notifications = list(
            (await uow.session.execute(select(Notification).order_by(Notification.created_at)))
            .scalars()
            .all()
        )
        deliveries = (
            await uow.session.execute(
                text(
                    "SELECT channel, status, provider_message_id, provider_name, outcome, "
                    "delivered_at FROM notification_deliveries"
                )
            )
        ).all()
        outbox_rows = (
            await uow.session.execute(text("SELECT event_type, payload::text FROM outbox_events"))
        ).all()

    # Exactly the two genuine lifecycle notifications - nothing else.
    assert len(notifications) == 2
    by_type = {n.notification_type: n for n in notifications}
    assert set(by_type) == {"job_cancelled", "job_expired"}
    assert by_type["job_cancelled"].user_id == employer_cancelled
    assert by_type["job_expired"].user_id == employer_expired
    assert by_type["job_cancelled"].dedupe_key != by_type["job_expired"].dedupe_key

    # Cancellation and automatic expiry stay distinct: separate origins on the
    # durable intents, separate notification types, separate template codes.
    origins = {row[0]: json.loads(row[1])["origin"] for row in outbox_rows}
    assert origins["job.cancelled"] == "employer"
    assert origins["job.expired"] == "expiry"
    assert (
        by_type["job_cancelled"].title_code != by_type["job_expired"].title_code
        or by_type["job_cancelled"].body_code != by_type["job_expired"].body_code
    )

    # Safe typed parameters rendered through the existing localized catalogue.
    for notification in notifications:
        assert notification.params == {}
        assert notification.rendered_title
        assert notification.rendered_body
    assert by_type["job_expired"].language == "or"

    # No provider delivery is falsely claimed: the in-app channel legitimately
    # lands in the recipient's inbox ("delivered"/"confirmed" with delivery
    # instants), while every external channel stays queued with no provider
    # identity, outcome or delivery instant at all.
    assert deliveries, "materialization must produce its delivery intents"
    for channel, status, provider_message_id, provider_name, outcome, delivered_at in deliveries:
        if channel == "in_app":
            assert status == "delivered"
            assert outcome == "confirmed"
            assert delivered_at is not None
        else:
            assert status == "queued"
            assert outcome is None
            assert delivered_at is None
        assert provider_message_id is None
        assert provider_name is None

    # No unsupported job.created event, and nothing worker-matching.
    assert {row[0] for row in outbox_rows} == {"job.cancelled", "job.expired"}

    # Repeat processing does not duplicate the logical notification: the
    # processed events are not claimed again, and re-materializing the same
    # durable key returns the existing notification.
    second = await publisher.run_once()
    assert second == {"claimed": 0, "processed": 0, "failed": 0}
    async with UnitOfWork(sessionmaker) as uow:
        repeated = await publisher.notifications.materialize_outbox_event(
            uow.session,
            event_key=f"job.cancelled:{job_cancelled}:v2",
            event_type="job.cancelled",
            aggregate_id=uuid.UUID(job_cancelled),
            payload={
                "user_id": str(employer_cancelled),
                "job_id": job_cancelled,
                "origin": "employer",
            },
        )
    assert repeated is not None
    assert repeated[0] == by_type["job_cancelled"].id
    async with UnitOfWork(sessionmaker) as uow:
        total = await uow.session.scalar(text("SELECT count(*) FROM notifications"))
    assert total == 2
