"""The ``REQUEST_EXPIRE`` Mode A handler (Prompt 12, reusing Prompt 09 wholly).

Contract, in the binding order established by D-09-02 and mirrored from
:mod:`app.modules.jobs.expiry`:

1. lock the business rows (``jobs``, then ``job_requests``) — never the action
   row first;
2. establish the action fence (``ctx.fence()``), which rejects a stale,
   cancelled, superseded or expired claim;
3. revalidate the *live* authoritative facts: the payload belongs to this
   request, the payload deadline is still the row's deadline, the request is
   still ``PENDING`` and ``now >= expires_at``;
4. apply only ``PENDING -> EXPIRED`` — no response observation, no Honour event
   (Part M6 fairness), and a job that is reopened or expired by the same
   predicate the HTTP paths use;
5. enqueue the notification intents and complete the action, all in the
   caller's transaction.

Because everything commits together, a failure of history, scheduling or outbox
rolls the whole expiry back; because the fence precedes the mutation, a stale
worker's write is rolled back rather than committed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select

from app.db.models.jobs import Job, JobRequest
from app.modules.jobs.state import JobActorKind
from app.modules.requests.service import RequestService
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
            FailureClass.INVALID_PAYLOAD, f"invalid {field} in REQUEST_EXPIRE payload"
        ) from exc
    if parsed.tzinfo is None:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD,
            f"{field} in REQUEST_EXPIRE payload must be timezone-aware",
        )
    return parsed


def _parse_uuid(value: Any, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD, f"invalid {field} in REQUEST_EXPIRE payload"
        ) from exc


async def request_expire(ctx: HandlerContext) -> HandlerResult:
    """Expire one unanswered request at its authoritative deadline."""
    payload = ctx.claim.payload
    request_id = _parse_uuid(payload.get("request_id"), "request_id")
    if request_id != ctx.claim.entity_id:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD,
            "REQUEST_EXPIRE payload request_id does not match the entity",
        )
    job_id = _parse_uuid(payload.get("job_id"), "job_id")
    scheduled_sent_at = _parse_instant(payload.get("sent_at"), "sent_at")
    scheduled_deadline = _parse_instant(payload.get("deadline"), "deadline")

    # 1. Business rows first, in the documented order: jobs -> job_requests.
    job = (
        await ctx.session.execute(select(Job).where(Job.id == job_id).with_for_update())
    ).scalar_one_or_none()
    request = (
        await ctx.session.execute(
            select(JobRequest).where(JobRequest.id == request_id).with_for_update()
        )
    ).scalar_one_or_none()
    # 2. Mandatory action fence, only after the business locks.
    await ctx.fence()

    # 3. Live revalidation. Due does not mean authorized.
    if request is None:
        return ctx.noop("request_missing")
    if request.status != "PENDING":
        return ctx.noop("state_moved_on")
    if request.sent_at != scheduled_sent_at or request.expires_at != scheduled_deadline:
        return ctx.noop("deadline_superseded")
    now = ctx.clock.now()
    if now < request.expires_at:
        return ctx.noop("deadline_not_reached")
    if job is None or job.id != request.job_id:
        return ctx.noop("job_missing")

    # 4. The authorized transition: status only. No responded_at, no
    #    response_seconds, no Honour event — silence is not a response.
    # The persisted offer is the only authority for the mode: a scheduled action
    # must never re-derive it from a deployment default or from its own state map.
    service = RequestService(
        None,
        ctx.clock,
        ctx.settings,
        deployment_payment_mode=request.payment_mode,
    )
    request.status = "EXPIRED"
    request.updated_at = now
    await ctx.session.flush()

    await service._close_job_after_request(
        ctx.session,
        job=job,
        request=request,
        actor_kind=JobActorKind.SYSTEM,
        actor_id=None,
        reason="request.expired",
        now=now,
    )

    # 5. Durable notification intents: the worker learns the offer lapsed, the
    #    employer learns the listing is unclaimed. Both are mandatory.
    service._enqueue(
        ctx.session,
        event_key=f"request.expired:{request.id}",
        event_type="request.expired",
        aggregate_type="job_request",
        aggregate_id=request.id,
        payload={
            "user_id": str(request.worker_id),
            "request_id": str(request.id),
            "job_id": str(job.id),
            "role": "worker",
        },
        now=now,
    )
    if job.status == "OPEN":
        service._enqueue(
            ctx.session,
            event_key=f"job.reopened:{job.id}:v{job.version}",
            event_type="job.reopened",
            aggregate_type="job",
            aggregate_id=job.id,
            payload={
                "user_id": str(job.employer_id),
                "job_id": str(job.id),
                "role": "employer",
            },
            now=now,
        )
    return ctx.done(
        request_id=str(request.id),
        job_id=str(job.id),
        job_status=job.status,
        expired_at=now.isoformat(),
        response_measured=False,
    )


__all__ = ["request_expire"]
