"""The Prompt 11 Mode A scheduler handlers (Parts M8/E11).

Three genuinely implementable handlers, each atomic with its action
completion: ``MATCH_BLAST`` (select and notify one generation of candidates
for a newly published job), ``AVAILABILITY_EXPIRE`` (clear one stale
availability generation) and ``INTEREST_BATCH_SUMMARY`` (one batched interest
summary per closed window). Every one follows the binding D-09-02 order —
business row locks first, then :meth:`HandlerContext.fence`, then the
transition — and completes an obsolete action as an explicit safe no-op. No
placeholder ever returns success for unavailable work.
"""

from __future__ import annotations

import datetime as dt
import uuid

from app.modules.discovery.service import (
    INTEREST_BATCH_SUMMARY,
    MATCH_BLAST,
    WORKER_AVAILABILITY_ENTITY,
    DiscoveryService,
)
from app.modules.scheduler.contracts import (
    FailureClass,
    HandlerContext,
    HandlerResult,
    TerminalFailureError,
)


def _parse_instant(value: object, field: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD, f"invalid {field} in payload"
        ) from exc
    if parsed.tzinfo is None:
        raise TerminalFailureError(FailureClass.INVALID_PAYLOAD, f"{field} must be timezone-aware")
    return parsed


def _parse_uuid(value: object, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD, f"invalid {field} in payload"
        ) from exc


def _service(ctx: HandlerContext) -> DiscoveryService:
    return DiscoveryService(None, ctx.clock, ctx.settings)


async def match_blast(ctx: HandlerContext) -> HandlerResult:
    """``MATCH_BLAST``: one generation of candidate notifications per job."""
    payload = ctx.claim.payload
    job_id = _parse_uuid(payload.get("job_id"), "job_id")
    if job_id != ctx.claim.entity_id:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD,
            "MATCH_BLAST payload job_id does not match the entity",
        )
    job_created_at = _parse_instant(payload.get("job_created_at"), "job_created_at")

    outcome = await _service(ctx).execute_match_blast(
        ctx.session,
        job_id=job_id,
        job_created_at=job_created_at,
        now=ctx.clock.now(),
        fence=ctx.fence,
    )
    if "noop" in outcome:
        return ctx.noop(str(outcome["noop"]))
    return ctx.done(**outcome)


async def availability_expire(ctx: HandlerContext) -> HandlerResult:
    """``AVAILABILITY_EXPIRE``: clear one stale availability flag generation."""
    payload = ctx.claim.payload
    worker_user_id = _parse_uuid(payload.get("worker_user_id"), "worker_user_id")
    worker_profile_id = _parse_uuid(payload.get("worker_profile_id"), "worker_profile_id")
    if worker_profile_id != ctx.claim.entity_id:
        raise TerminalFailureError(
            FailureClass.INVALID_PAYLOAD,
            "AVAILABILITY_EXPIRE payload worker_profile_id does not match the entity",
        )
    refresh_anchor = _parse_instant(payload.get("refresh_anchor"), "refresh_anchor")
    deadline = _parse_instant(payload.get("deadline"), "deadline")

    outcome = await _service(ctx).execute_availability_expire(
        ctx.session,
        worker_user_id=worker_user_id,
        worker_profile_id=worker_profile_id,
        refresh_anchor=refresh_anchor,
        deadline=deadline,
        now=ctx.clock.now(),
        fence=ctx.fence,
    )
    if "noop" in outcome:
        return ctx.noop(str(outcome["noop"]))
    return ctx.done(**outcome)


async def interest_batch_summary(ctx: HandlerContext) -> HandlerResult:
    """``INTEREST_BATCH_SUMMARY``: one batched summary per closed window."""
    payload = ctx.claim.payload
    job_id = _parse_uuid(payload.get("job_id"), "job_id")
    window_start = _parse_instant(payload.get("window_start"), "window_start")
    window_end = _parse_instant(payload.get("window_end"), "window_end")

    outcome = await _service(ctx).execute_interest_batch(
        ctx.session,
        job_id=job_id,
        window_start=window_start,
        window_end=window_end,
        now=ctx.clock.now(),
        fence=ctx.fence,
    )
    if "noop" in outcome:
        return ctx.noop(str(outcome["noop"]))
    return ctx.done(**outcome)


__all__ = [
    "INTEREST_BATCH_SUMMARY",
    "MATCH_BLAST",
    "WORKER_AVAILABILITY_ENTITY",
    "availability_expire",
    "interest_batch_summary",
    "match_blast",
]
