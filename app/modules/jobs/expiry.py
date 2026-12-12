"""The ``JOB_EXPIRE`` Mode A handler (Prompt 10, reusing Prompt 09 wholly).

Contract, in the binding order established by D-09-02:

1. lock the business row (``jobs``) — not the action row — first;
2. establish the action fence (``ctx.fence()``), which rejects a stale,
   cancelled, superseded or expired claim;
3. revalidate the *live* authoritative facts: the job is still ``OPEN``, the
   payload belongs to this job, and the deadline this generation was scheduled
   for is still the current deadline (``now >= due``);
4. refuse to expire anything that carries a commitment owned by a later prompt
   (request, assignment, reservation, tranche, work record) — an explicit safe
   no-op, never a silent expiry of somebody's obligation;
5. apply only ``OPEN -> EXPIRED``: append the immutable history row, enqueue the
   notification intent through the transactional outbox and complete the action,
   all in the caller's transaction.

Because everything commits together, a failure of history, outbox or action
completion rolls the whole expiry back. Because the fence precedes the business
mutation, a stale worker's write is rolled back rather than committed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select

from app.db.models.jobs import Job, JobStatusEvent
from app.db.models.trust_ops import OutboxEvent
from app.modules.jobs import repository as job_repository
from app.modules.jobs.service import IDLE_DAYS_KEY, JOB_EXPIRE, expiry_deadline
from app.modules.jobs.state import Transition, occurrence_key
from app.modules.scheduler.contracts import (
    FailureClass,
    HandlerContext,
    HandlerResult,
    TerminalFailureError,
)


def _parse_instant(value: Any, field: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD, f"invalid {field} in JOB_EXPIRE payload"
        ) from exc
    if parsed.tzinfo is None:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD,
            f"{field} in JOB_EXPIRE payload must be timezone-aware",
        )
    return parsed


def _parse_date(value: Any, field: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD, f"invalid {field} in JOB_EXPIRE payload"
        ) from exc


async def idle_days_for(ctx: HandlerContext) -> int:
    """The binding idle interval, read live rather than trusted from the payload."""
    from app.modules.reference.settings_registry import BY_KEY

    reader = getattr(ctx, "settings", None)
    if reader is None:
        return int(BY_KEY[IDLE_DAYS_KEY].default)
    return int(await reader.get(IDLE_DAYS_KEY))


async def job_expire(ctx: HandlerContext) -> HandlerResult:
    payload = ctx.claim.payload
    if str(payload.get("job_id")) != str(ctx.claim.entity_id):
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD, "JOB_EXPIRE payload job_id does not match the entity"
        )
    scheduled_deadline = _parse_instant(payload.get("deadline"), "deadline")
    scheduled_start = _parse_date(payload.get("start_date"), "start_date")
    scheduled_anchor = _parse_instant(payload.get("activity_anchor"), "activity_anchor")

    # 1. Business row lock first (M8 order), then the mandatory action fence.
    job = (
        await ctx.session.execute(
            select(Job).where(Job.id == ctx.claim.entity_id).with_for_update()
        )
    ).scalar_one_or_none()
    await ctx.fence()

    # 3. Live revalidation. Due does not mean authorized.
    if job is None:
        return ctx.noop("job_missing")
    if job.status != "OPEN":
        return ctx.noop("state_moved_on")
    if job.start_date != scheduled_start:
        return ctx.noop("deadline_superseded")
    if (job.last_activity_at or job.created_at) != scheduled_anchor:
        return ctx.noop("deadline_superseded")
    current_deadline = expiry_deadline(
        start_date=job.start_date,
        created_at=job.created_at,
        last_activity_at=job.last_activity_at,
        idle_days=await idle_days_for(ctx),
    )
    if current_deadline != scheduled_deadline:
        return ctx.noop("deadline_superseded")
    if ctx.clock.now() < current_deadline:
        return ctx.noop("deadline_not_reached")

    # 4. Never expire a job that carries a *live* commitment. A terminal request
    #    (REJECTED/WITHDRAWN/EXPIRED) is history, not an obligation: refusing on it
    #    made the listing unexpirable forever, because the reopen path re-armed the
    #    deadline and the next claim no-opped on the same old rows.
    if await _has_commitment(ctx.session, job.id):
        await _keep_reopened_listing_armed(ctx)
        return ctx.noop("outstanding_commitment")

    # 5. The authorized transition plus its immutable history and outbox intent.
    now = ctx.clock.now()
    previous = job.status
    job.status = "EXPIRED"
    job.version = int(job.version) + 1
    job.updated_at = now
    await ctx.session.flush()

    event = JobStatusEvent(
        job_id=job.id,
        from_status=previous,
        to_status=job.status,
        actor_type="system",
        actor_id=None,
        reason="job.expired",
        meta={
            "action_type": JOB_EXPIRE,
            "logical_key": ctx.claim.logical_key,
            "version": int(job.version),
        },
        occurrence_key=occurrence_key(Transition.EXPIRE, job.id, f"v{job.version}"),
        created_at=now,
    )
    await job_repository.add_status_event(ctx.session, event)
    ctx.session.raw.add(
        OutboxEvent(
            event_key=f"job.expired:{job.id}:v{job.version}",
            event_type="job.expired",
            aggregate_type="job",
            aggregate_id=job.id,
            payload={
                "user_id": str(job.employer_id),
                "job_id": str(job.id),
                "origin": "expiry",
            },
            next_attempt_at=now,
        )
    )
    return ctx.done(job_id=str(job.id), expired_at=now.isoformat())


async def _has_commitment(session: Any, job_id: uuid.UUID) -> bool:
    """Whether any *live* obligation currently blocks closing the listing.

    A pending request is a live obligation. Terminal requests are not: they are
    permanently retained history, and treating them as live made the expiry
    obligation unsatisfiable.
    """
    return bool(
        await job_repository.pending_request_exists(session, job_id)
        or await job_repository.live_assignment_exists(session, job_id)
        or await job_repository.active_reservation_exists(session, job_id)
        or await job_repository.tranche_exists(session, job_id)
        or await job_repository.work_record_exists(session, job_id)
    )


async def _keep_reopened_listing_armed(ctx: HandlerContext) -> None:
    """Leave a still-eligible ``OPEN`` listing owning a live expiry timer.

    A job can be ``OPEN`` with a terminal request history and an already-completed
    generation -- exactly what a reopen produces when the new deadline had already
    passed. Completing this generation without arming another would make the
    listing immortal: no timer, no reopen, no expiry. This schedules the next
    generation for the *same* authoritative deadline so the engine re-evaluates it
    later instead of looping now.
    """
    from app.modules.scheduler import repository as scheduler_repository
    from app.modules.scheduler import service as scheduler

    job_id = ctx.claim.entity_id
    live = await scheduler_repository.pending_exists(ctx.session, JOB_EXPIRE, job_id)
    if live:
        return
    due = _parse_instant(ctx.claim.payload.get("deadline"), "deadline")
    if due <= ctx.clock.now():
        # Never schedule into the past: the next tick would claim it and rewrite a
        # listing that may have been offered out in the meantime. The reopen path
        # closes an overdue listing instead of re-arming it.
        return
    generation = await scheduler_repository.latest_generation(ctx.session, JOB_EXPIRE, job_id)
    await scheduler.schedule(
        ctx.session,
        action_type=JOB_EXPIRE,
        entity_type=ctx.claim.entity_type,
        entity_id=job_id,
        run_at=due,
        payload=dict(ctx.claim.payload),
        generation=generation + 1,
    )


__all__ = ["idle_days_for", "job_expire"]
