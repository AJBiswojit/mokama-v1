"""Prompt 11 §34 items 4-5: match blasts and availability expiry on real data.

Every case exercises the durable identities, the Mode A fence, the documented
lock order and the exact quota/tier rules — no mocks of any repository.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import EmployerProfile, WorkerProfile
from app.db.models.reference import Block
from app.db.models.trust_ops import HonourEvent, ScheduledAction
from app.modules.discovery.service import (
    MATCH_BLAST,
    DiscoveryService,
    match_blast_logical_key,
    trigger_match_blast,
)
from app.modules.jobs.service import JobService, Principal
from app.modules.users.service import ProfileService
from sqlalchemy import select

from tests.integration.discovery_support import (
    StubSettings,
    add_job_row,
    claim_and_run,
    job_row,
    make_worker_profile,
    outbox_events,
)
from tests.integration.jobs_support import (
    job_create_body,
    make_employer,
    reference_data,
)

NOW = dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.UTC)


class Registry:
    async def get_fresh(self, key: str) -> int | bool:
        return {"MIN_AGE_YEARS": 18, "MAX_TRADES_PER_WORKER": 3, "AUTO_APPROVE_ENABLED": True}[key]


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set(self, now: dt.datetime) -> None:
        self._now = now

    async def sleep(self, seconds: float) -> None:
        return None


async def _employer_with_profile(
    sessions: Any, now: dt.datetime, refs: dict[str, uuid.UUID]
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """(user_id, session_id, employer_profile_id)."""
    user_id, session_id = await make_employer(sessions, now=now, refs=refs)
    async with UnitOfWork(sessions) as uow:
        profile_id = (
            await uow.session.execute(
                select(EmployerProfile.id).where(EmployerProfile.user_id == user_id)
            )
        ).scalar_one()
    return user_id, session_id, profile_id


async def _actions(sessionmaker: Any, *, entity_id: uuid.UUID) -> list[ScheduledAction]:
    async with UnitOfWork(sessionmaker) as uow:
        result = list(
            (
                await uow.session.execute(
                    select(ScheduledAction)
                    .where(ScheduledAction.entity_id == entity_id)
                    .order_by(ScheduledAction.action_type, ScheduledAction.generation)
                )
            ).scalars()
        )

    return result


async def _blasts(sessionmaker: Any, job_id: uuid.UUID) -> list[Any]:
    from app.db.models.jobs import MatchBlast

    async with UnitOfWork(sessionmaker) as uow:
        result = list(
            (
                await uow.session.execute(
                    select(MatchBlast)
                    .where(MatchBlast.job_id == job_id)
                    .order_by(MatchBlast.sent_at, MatchBlast.id)
                )
            ).scalars()
        )

    return result


async def _profile_row(sessionmaker: Any, user_id: uuid.UUID) -> WorkerProfile:
    async with UnitOfWork(sessionmaker) as uow:
        result = (
            await uow.session.execute(select(WorkerProfile).where(WorkerProfile.user_id == user_id))
        ).scalar_one()

    return result  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# §34 item 4: match blasts
# ---------------------------------------------------------------------------


async def test_job_creation_triggers_exactly_one_durable_match_blast(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """POST /jobs gains only the atomic trigger: identity MATCH_BLAST:job:{id}:v1."""
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    user_id, _sid, _pid = await _employer_with_profile(sessionmaker, NOW, refs)
    svc = JobService(sessionmaker, clock, StubSettings())
    principal = Principal(user_id=user_id, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        created = await svc.create(uow.session, principal=principal, body=job_create_body(refs))
    job_id = uuid.UUID(created["job"]["id"])
    actions = await _actions(sessionmaker, entity_id=job_id)
    types = sorted(a.action_type for a in actions)
    assert types == ["JOB_EXPIRE", "MATCH_BLAST"]
    blast_action = next(a for a in actions if a.action_type == MATCH_BLAST)
    assert blast_action.logical_key == match_blast_logical_key(job_id)
    assert blast_action.logical_key == f"MATCH_BLAST:job:{job_id}:v1"
    assert blast_action.run_at == NOW
    payload = dict(blast_action.payload or {})
    assert payload["job_id"] == str(job_id)

    # The external contract of creation is otherwise unchanged: one job and
    # one creation history event.
    from app.db.models.jobs import JobStatusEvent

    async with UnitOfWork(sessionmaker) as uow:
        events = list(
            (
                await uow.session.execute(
                    select(JobStatusEvent).where(JobStatusEvent.job_id == job_id)
                )
            ).scalars()
        )
    assert [e.to_status for e in events] == ["OPEN"]

    # A duplicated create signal can never produce a second blast generation.
    job = await job_row(sessionmaker, job_id)
    async with UnitOfWork(sessionmaker) as uow:
        await trigger_match_blast(uow.session, job=job, now=NOW)
    actions = await _actions(sessionmaker, entity_id=job_id)
    assert len([a for a in actions if a.action_type == MATCH_BLAST]) == 1


async def test_match_blast_selection_tier_precedence_size_cap_and_backfill(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Tier first (block > district > pincode), score within tier, cap 2, backfill."""
    refs = await reference_data(sessionmaker)
    other = await reference_data(sessionmaker, label="Elsewhere")
    clock = Clock(NOW)
    user_id, _sid, _pid = await _employer_with_profile(sessionmaker, NOW, refs)
    settings = StubSettings(MATCH_BLAST_SIZE=2, MATCH_BLASTS_PER_WORKER_PER_DAY=5)
    job_svc = JobService(sessionmaker, clock, StubSettings())
    principal = Principal(user_id=user_id, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        created = await job_svc.create(uow.session, principal=principal, body=job_create_body(refs))
    job_id = uuid.UUID(created["job"]["id"])

    # A second block inside the anchor district for the district-tier worker.
    second_block = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            Block(id=second_block, district_id=refs["district"], name_en="Second Block")
        )
    district_worker = await make_worker_profile(
        sessionmaker,
        now=NOW,
        refs=refs,
        honour_score=100,
        block_id=second_block,
        pincode="751001",
    )
    pincode_worker = await make_worker_profile(
        sessionmaker, now=NOW, refs=other, pincode="752100", trade_id=refs["trade"]
    )
    block_worker_low = await make_worker_profile(sessionmaker, now=NOW, refs=refs, honour_score=10)
    block_worker_high = await make_worker_profile(sessionmaker, now=NOW, refs=refs, honour_score=90)
    outside = await make_worker_profile(
        sessionmaker, now=NOW, refs=other, pincode="751001", trade_id=refs["trade"]
    )

    outcome = await claim_and_run(
        sessionmaker, clock, action_type=MATCH_BLAST, entity_id=job_id, settings=settings
    )
    selected = [uuid.UUID(s) for s in outcome["selected"]]
    # Size cap 2: the block tier takes both slots, higher score first.
    assert selected == [block_worker_high, block_worker_low]
    assert district_worker not in selected
    assert pincode_worker not in selected
    assert outside not in selected
    blasts = await _blasts(sessionmaker, job_id)
    # UUID-keyed rows have no insertion-order column: membership + tier are the
    # durable evidence; selection ORDER is asserted through the handler outcome.
    assert {b.worker_id for b in blasts} == set(selected)
    assert all(b.tier == "block" for b in blasts)
    events = await outbox_events(sessionmaker, event_type="match_blast.new_job")
    assert {e.event_key for e in events} == {
        f"match_blast.new_job:{job_id}:{block_worker_high}",
        f"match_blast.new_job:{job_id}:{block_worker_low}",
    }

    # Second job, daily cap 1: both block-tier workers are cap-reached and the
    # selection backfills down the tier order without failing the blast.
    async with UnitOfWork(sessionmaker) as uow:
        created_two = await job_svc.create(
            uow.session, principal=principal, body=job_create_body(refs)
        )
    job_two = uuid.UUID(created_two["job"]["id"])
    settings_two = StubSettings(MATCH_BLAST_SIZE=2, MATCH_BLASTS_PER_WORKER_PER_DAY=1)
    outcome_two = await claim_and_run(
        sessionmaker, clock, action_type=MATCH_BLAST, entity_id=job_two, settings=settings_two
    )
    selected_two = [uuid.UUID(s) for s in outcome_two["selected"]]
    assert block_worker_high not in selected_two
    assert block_worker_low not in selected_two
    assert selected_two == [district_worker, pincode_worker]


async def test_cancelled_job_leaves_nothing_claimable_and_no_notifications(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    user_id, _sid, _pid = await _employer_with_profile(sessionmaker, NOW, refs)
    svc = JobService(sessionmaker, clock, StubSettings())
    principal = Principal(user_id=user_id, session_id=uuid.uuid4())
    async with UnitOfWork(sessionmaker) as uow:
        created = await svc.create(uow.session, principal=principal, body=job_create_body(refs))
    job_id = uuid.UUID(created["job"]["id"])
    from app.modules.jobs.schemas import JobCancel, ReasonCode

    async with UnitOfWork(sessionmaker) as uow:
        cancelled = await svc.cancel(
            uow.session,
            principal=principal,
            job_id=job_id,
            body=JobCancel(reason_code=ReasonCode.PLANS_CHANGED),
        )
    assert cancelled["job"]["status"] == "CANCELLED"
    actions = await _actions(sessionmaker, entity_id=job_id)
    blast_action = next(a for a in actions if a.action_type == MATCH_BLAST)
    assert blast_action.status == "cancelled"
    # Nothing is claimable: the engine would simply do nothing.
    from app.modules.scheduler import repository as scheduler_repository

    async with UnitOfWork(sessionmaker) as uow:
        rows = await scheduler_repository.claim_due(
            uow.session,
            now=NOW + dt.timedelta(days=1),
            limit=10,
            max_attempts=5,
            lease_seconds=60,
        )
    assert [r for r in rows if r.entity_id == job_id] == []
    assert await outbox_events(sessionmaker, event_type="match_blast.new_job") == []


async def test_legacy_reconciliation_is_bounded_oldest_first_and_identity_reusing(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    user_id, _sid, profile_id = await _employer_with_profile(sessionmaker, NOW, refs)
    old_job = await add_job_row(
        sessionmaker,
        employer_id=user_id,
        employer_profile_id=profile_id,
        refs=refs,
        now=NOW - dt.timedelta(days=30),
        start_date=dt.date(2026, 12, 20),
    )
    mid_job = await add_job_row(
        sessionmaker,
        employer_id=user_id,
        employer_profile_id=profile_id,
        refs=refs,
        now=NOW - dt.timedelta(days=10),
        start_date=dt.date(2026, 12, 21),
    )
    # One job already carries a blast generation: it must be skipped.
    already = await add_job_row(
        sessionmaker,
        employer_id=user_id,
        employer_profile_id=profile_id,
        refs=refs,
        now=NOW - dt.timedelta(days=40),
        start_date=dt.date(2026, 12, 22),
    )
    job = await job_row(sessionmaker, already)
    async with UnitOfWork(sessionmaker) as uow:
        await trigger_match_blast(uow.session, job=job, now=NOW - dt.timedelta(days=1))

    svc = DiscoveryService(sessionmaker, clock, StubSettings())
    async with UnitOfWork(sessionmaker) as uow:
        result = await svc.run_legacy_reconciliation(uow.session, now=NOW)
    assert result["limit"] == 20
    assert str(already) in result["skipped"]
    assert result["scheduled"] == [str(old_job), str(mid_job)]  # oldest first
    # The same canonical identity is reused, and created_at is never backfilled.
    old_actions = await _actions(sessionmaker, entity_id=old_job)
    blast_action = next(a for a in old_actions if a.action_type == MATCH_BLAST)
    assert blast_action.logical_key == f"MATCH_BLAST:job:{old_job}:v1"
    payload = dict(blast_action.payload or {})
    assert payload["job_created_at"] == (NOW - dt.timedelta(days=30)).isoformat()

    # D-11-18: a reconciled action is an ordinary scheduled row, so the normal
    # scheduler claims it and the registered handler executes it. Nothing is
    # blasted inline inside the operator call.
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs, honour_score=80)
    assert await _blasts(sessionmaker, old_job) == []
    run_at = blast_action.run_at
    clock.set(max(run_at, NOW))
    # The action is claimable and, once run, writes real blast + outbox rows.
    outcome = await claim_and_run(
        sessionmaker,
        clock,
        action_type=MATCH_BLAST,
        entity_id=old_job,
        settings=StubSettings(MATCH_BLAST_SIZE=1),
    )
    assert outcome["job_id"] == str(old_job)
    blasts = await _blasts(sessionmaker, old_job)
    assert len(blasts) == 1
    assert blasts[0].worker_id == worker
    # The blast timestamp is the execution time, never the legacy job's creation.
    assert blasts[0].sent_at == clock.now()
    intents = await outbox_events(sessionmaker, event_type="match_blast.new_job")
    assert [i.event_key for i in intents] == [f"match_blast.new_job:{old_job}:{worker}"]


# ---------------------------------------------------------------------------
# §34 item 5: availability
# ---------------------------------------------------------------------------


async def test_availability_refresh_supersedes_and_disable_cancels(
    sessionmaker: Any, truncate_tables: None
) -> None:
    from app.modules.users.availability import AVAILABILITY_TTL_SECONDS

    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    svc = ProfileService(sessionmaker, clock, StubSettings(), Registry())

    first = await svc.availability(worker, True)
    assert first["is_available"] is True
    deadline = dt.datetime.fromisoformat(first["available_until"])
    assert deadline == NOW + dt.timedelta(seconds=AVAILABILITY_TTL_SECONDS)
    profile = await _profile_row(sessionmaker, worker)
    actions = await _actions(sessionmaker, entity_id=profile.id)
    assert [a.action_type for a in actions] == ["AVAILABILITY_EXPIRE"]
    gen1 = actions[0]
    assert gen1.generation == 1
    assert gen1.run_at == deadline

    # A second refresh supersedes generation 1 and anchors generation 2.
    clock.set(NOW + dt.timedelta(hours=1))
    second = await svc.availability(worker, True)
    deadline2 = dt.datetime.fromisoformat(second["available_until"])
    actions = await _actions(sessionmaker, entity_id=profile.id)
    by_gen = {a.generation: a for a in actions}
    assert by_gen[1].status == "cancelled"
    assert by_gen[1].superseded_by == by_gen[2].id
    assert by_gen[2].status == "pending"
    assert by_gen[2].run_at == deadline2

    # Manual unavailability cancels the pending generation immediately.
    third = await svc.availability(worker, False)
    assert third["is_available"] is False
    assert third["available_until"] is None
    actions = await _actions(sessionmaker, entity_id=profile.id)
    assert all(a.status != "pending" for a in actions)
    refreshed = await _profile_row(sessionmaker, worker)
    assert refreshed.is_available is False


async def test_availability_expire_handler_clears_only_the_stale_flag(
    sessionmaker: Any, truncate_tables: None
) -> None:
    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    svc = ProfileService(sessionmaker, clock, StubSettings(), Registry())
    await svc.availability(worker, True)
    profile = await _profile_row(sessionmaker, worker)

    clock.set(NOW + dt.timedelta(hours=24, seconds=1))
    outcome = await claim_and_run(
        sessionmaker,
        clock,
        action_type="AVAILABILITY_EXPIRE",
        entity_id=profile.id,
    )
    assert outcome.get("noop") is None
    refreshed = await _profile_row(sessionmaker, worker)
    assert refreshed.is_available is False
    # Only the stale flag changed; the anchor and every other field survive.
    assert refreshed.available_updated_at == NOW
    assert refreshed.honour_score == 50
    # Expired availability never creates an Honour event.
    async with UnitOfWork(sessionmaker) as uow:
        honour_rows = list(
            (
                await uow.session.execute(select(HonourEvent).where(HonourEvent.user_id == worker))
            ).scalars()
        )
    assert honour_rows == []


async def test_stale_availability_generation_fails_its_fence(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """A superseded claim can never clear the refreshed generation's flag."""
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler.contracts import Claim, HandlerContext, StaleClaimError
    from app.modules.scheduler.handlers import production_registry

    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs)
    svc = ProfileService(sessionmaker, clock, StubSettings(), Registry())
    await svc.availability(worker, True)

    # Claim generation 1 at its deadline, then refresh: the claimed generation
    # is cancelled (D-10-09) and a new generation owns the expiry.
    clock.set(NOW + dt.timedelta(hours=24, seconds=1))
    async with UnitOfWork(sessionmaker) as uow:
        rows = await scheduler_repository.claim_due(
            uow.session, now=clock.now(), limit=10, max_attempts=5, lease_seconds=60
        )
    row = rows[0]
    stale_claim = Claim(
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
    await svc.availability(worker, True)

    handler = production_registry().get("AVAILABILITY_EXPIRE")
    assert handler is not None
    with pytest.raises(StaleClaimError):
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session,
                claim=stale_claim,
                clock=clock,
                settings=StubSettings(),
            )
            await handler.run(ctx)  # type: ignore[arg-type]

    # The refreshed generation is live and clears the flag at its own deadline
    # (the second refresh anchored at NOW+24h1s, so its deadline is +48h1s).
    profile = await _profile_row(sessionmaker, worker)
    clock.set(NOW + dt.timedelta(hours=48, seconds=2))
    outcome = await claim_and_run(
        sessionmaker, clock, action_type="AVAILABILITY_EXPIRE", entity_id=profile.id
    )
    assert outcome.get("noop") is None
    refreshed = await _profile_row(sessionmaker, worker)
    assert refreshed.is_available is False
    assert refreshed.available_updated_at == NOW + dt.timedelta(hours=24, seconds=1)


# ---------------------------------------------------------------------------
# Concurrency: the per-worker daily blast cap survives two real jobs racing
# ---------------------------------------------------------------------------


async def _blast_count(sessionmaker: Any, worker: uuid.UUID) -> int:
    """Count one worker's committed blast rows (parameterized)."""
    from sqlalchemy import text

    async with UnitOfWork(sessionmaker) as uow:
        value = await uow.session.scalar(
            text("SELECT count(*) FROM match_blasts WHERE worker_id = :w"), {"w": worker}
        )
    return int(value or 0)


async def _wait_for_lock_wait(sessionmaker: Any, *, budget_seconds: float = 15.0) -> None:
    import asyncio

    from sqlalchemy import text as _text

    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    while True:
        async with UnitOfWork(sessionmaker) as uow:
            waiting = await uow.session.scalar(
                _text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid != pg_backend_pid()")
            )
        if int(waiting or 0) > 0:
            return
        if loop.time() >= deadline:
            raise AssertionError("expected a PostgreSQL lock wait; none appeared")
        await asyncio.sleep(0.01)


async def test_concurrent_blasts_for_different_jobs_respect_the_worker_daily_cap(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """Two jobs blast the same worker at once; the cap is a committed invariant.

    Each job's blast is its own scheduled action. Worker W's daily cap is 1, and
    W is the only eligible candidate for both jobs. The two handler runs are
    independent transactions: the worker-chain row lock serializes their quota
    decisions, so the committed ``match_blasts`` count for W can never exceed
    the cap - one blast is written, the other job simply gets no second blast
    for W. This is PostgreSQL evidence, not a Redis counter.
    """
    import asyncio

    refs = await reference_data(sessionmaker)
    clock = Clock(NOW)
    user_id, _sid, profile_id = await _employer_with_profile(sessionmaker, NOW, refs)
    job_a = await add_job_row(
        sessionmaker,
        employer_id=user_id,
        employer_profile_id=profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2026, 12, 20),
    )
    job_b = await add_job_row(
        sessionmaker,
        employer_id=user_id,
        employer_profile_id=profile_id,
        refs=refs,
        now=NOW,
        start_date=dt.date(2026, 12, 21),
    )
    worker = await make_worker_profile(sessionmaker, now=NOW, refs=refs, honour_score=90)

    settings = StubSettings(MATCH_BLAST_SIZE=1, MATCH_BLASTS_PER_WORKER_PER_DAY=1)
    from app.modules.discovery.service import trigger_match_blast

    for job_id in (job_a, job_b):
        job = await job_row(sessionmaker, job_id)
        async with UnitOfWork(sessionmaker) as uow:
            await trigger_match_blast(uow.session, job=job, now=NOW)

    first_holds = asyncio.Event()
    release_first = asyncio.Event()

    # Execute through the registered handler, but hold the transaction open for
    # the first blast so the second genuinely contends on the worker lock.
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler.contracts import Claim, HandlerContext
    from app.modules.scheduler.handlers import production_registry

    async with UnitOfWork(sessionmaker) as uow:
        claimed = await scheduler_repository.claim_due(
            uow.session, now=NOW, limit=10, max_attempts=5, lease_seconds=60
        )
    claims = {row.entity_id: row for row in claimed if row.action_type == "MATCH_BLAST"}
    assert set(claims) == {job_a, job_b}

    def _claim(row: Any) -> Claim:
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

    handler = production_registry().get("MATCH_BLAST")
    assert handler is not None

    async def first() -> dict[str, Any]:
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session, claim=_claim(claims[job_a]), clock=clock, settings=settings
            )
            result = await handler.run(ctx)  # type: ignore[arg-type]
            first_holds.set()
            await release_first.wait()
        return dict(result.result or {})

    async def second() -> dict[str, Any]:
        async with UnitOfWork(sessionmaker) as uow:
            ctx = HandlerContext(
                session=uow.session, claim=_claim(claims[job_b]), clock=clock, settings=settings
            )
            result = await handler.run(ctx)  # type: ignore[arg-type]
        return dict(result.result or {})

    task_first = asyncio.create_task(first())
    task_second: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(first_holds.wait(), timeout=15)
        task_second = asyncio.create_task(second())
        await _wait_for_lock_wait(sessionmaker)
        assert not task_second.done(), "the second blast must block on the worker lock"
    finally:
        release_first.set()
        await asyncio.wait_for(task_first, timeout=15)
    assert task_second is not None
    second_result = await asyncio.wait_for(task_second, timeout=15)

    # Committed invariant: exactly one blast for the worker, never two.
    total = await _blast_count(sessionmaker, worker)
    assert total == 1, f"expected exactly one committed blast, got {total}"
    # And the losing job selected nobody for this worker.
    assert str(worker) not in [str(w) for w in second_result.get("selected", [])]
