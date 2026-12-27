"""Reusable scheduling service (Prompt 09 sections 6-8).

``schedule`` / ``cancel`` / ``reschedule`` / ``supersede`` run inside the
caller-owned transaction: a business mutation and its scheduled-action intents
commit together, and an outer rollback removes uncommitted intents. No method
commits independently, and Redis/ARQ is never evidence that work is scheduled.

Durable identity: ``logical_key`` is unique across every lifecycle state, so a
replayed schedule after completion, cancellation or terminal failure returns
the existing row instead of creating new work, and a conflicting payload under
one identity is rejected. Legitimate distinct occurrences carry distinct
logical keys and never collapse.

Lock-order contract: callers run these functions inside a transaction that
already holds its business row locks (Part M8 order); action rows are locked
last, exactly like handler execution, so no systematic inversion exists.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.core.errors import AppError
from app.core.uow import TransactionSession
from app.db.models.trust_ops import AuditLog, ScheduledAction
from app.modules.scheduler import repository
from app.modules.scheduler.contracts import (
    ActionConflictError,
    CancelResult,
    Claim,
    FailureClass,
    HandlerRegistry,
    HandlerResult,
    UnknownActionTypeError,
    retry_delay_seconds,
)
from app.modules.scheduler.manifest import BY_TYPE

MAX_ERROR_LENGTH = 500


class UnsupportedActionError(AppError):
    """Only implemented, allowlisted action types may be scheduled (M8)."""

    code = "SCHEDULER_ACTION_UNSUPPORTED"
    http_status = 500
    message_code = "error.internal"
    default_message = "An unexpected error occurred."


class InvalidActionStateError(AppError):
    """The requested lifecycle transition is not permitted."""

    code = "SCHEDULER_ACTION_STATE_INVALID"
    http_status = 409
    message_code = "error.conflict"
    default_message = "The resource state does not allow this operation."


@dataclass(frozen=True, slots=True)
class ScheduleResult:
    action: ScheduledAction
    created: bool


def business_logical_key(
    action_type: str, entity_type: str, entity_id: uuid.UUID, generation: int
) -> str:
    return f"{action_type}:{entity_type}:{entity_id}:v{generation}"


def occurrence_logical_key(action_type: str, ist_date: dt.date, generation: int) -> str:
    return f"{action_type}:daily:{ist_date.isoformat()}:v{generation}"


def _validated_payload(action_type: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    spec = BY_TYPE[action_type]
    model = spec.payload_model.model_validate(payload or {})
    return dict(model.model_dump())


def _require_implemented(action_type: str, registry: HandlerRegistry) -> None:
    if action_type not in BY_TYPE:
        raise UnknownActionTypeError(action_type)
    if registry.get(action_type) is None:
        raise UnsupportedActionError(details={"action_type": action_type})


async def schedule(
    session: TransactionSession,
    *,
    action_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    run_at: dt.datetime,
    registry: HandlerRegistry | None = None,
    payload: dict[str, Any] | None = None,
    generation: int = 1,
    logical_key: str | None = None,
) -> ScheduleResult:
    """Idempotently create one durable scheduled action in the caller's txn.

    Only action types with a registered production handler may be scheduled:
    a future manifest entry without a handler is refused here, so unimplemented
    work can never enter the queue.
    """
    if registry is None:
        from app.modules.scheduler.handlers import production_registry

        registry = production_registry()
    _require_implemented(action_type, registry)
    if run_at.tzinfo is None:
        raise ValueError("run_at must be timezone-aware (UTC)")
    normalized = _validated_payload(action_type, payload)
    key = logical_key or business_logical_key(action_type, entity_type, entity_id, generation)
    created = await repository.insert_action(
        session,
        logical_key=key,
        action_type=action_type,
        entity_type=entity_type,
        entity_id=entity_id,
        generation=generation,
        run_at=run_at,
        payload=normalized,
    )
    if created is not None:
        return ScheduleResult(action=created, created=True)
    existing = await repository.by_logical_key(session, key)
    if existing is None:  # pragma: no cover - unique index guarantees a winner
        raise ActionConflictError(f"lost identity race for {key}")
    if (existing.payload or {}) != normalized:
        raise ActionConflictError(f"conflicting payload for durable identity {key}")
    return ScheduleResult(action=existing, created=False)


async def _latest(
    session: TransactionSession, action_type: str, entity_id: uuid.UUID
) -> ScheduledAction | None:
    return (
        await session.raw.execute(
            select(ScheduledAction)
            .where(
                ScheduledAction.action_type == action_type,
                ScheduledAction.entity_id == entity_id,
            )
            .order_by(ScheduledAction.generation.desc(), ScheduledAction.id)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()


async def cancel(
    session: TransactionSession,
    *,
    action_type: str,
    entity_id: uuid.UUID,
    reason: str,
    now: dt.datetime,
) -> CancelResult:
    """Cancel the current generation of one action deterministically.

    A completed action is never reported cancelled (its business effect may
    already have committed) and terminal failure history is never erased. A
    claimed action is coordinated through the action-row lock: either this
    cancel wins and the running handler's fence rejects it, or the handler
    commits first and this cancel observes the completed state.
    """
    row = await _latest(session, action_type, entity_id)
    if row is None:
        raise InvalidActionStateError(details={"reason": "no_such_action"})
    return _cancel_row(row, reason=reason, now=now)


def _cancel_row(row: ScheduledAction, *, reason: str, now: dt.datetime) -> CancelResult:
    if row.status == "cancelled":
        return CancelResult.ALREADY_CANCELLED
    if row.status == "done":
        return CancelResult.REFUSED_COMPLETED
    if row.status == "failed":
        return CancelResult.REFUSED_FAILED
    if row.superseded_by is not None:
        return CancelResult.SUPERSEDED
    row.status = "cancelled"
    row.cancelled_at = now
    row.cancel_reason = reason[:200]
    row.lease_token = None
    row.lease_expires_at = None
    return CancelResult.CANCELLED


async def reschedule(
    session: TransactionSession,
    *,
    action_type: str,
    entity_id: uuid.UUID,
    run_at: dt.datetime,
    reason: str,
    now: dt.datetime,
) -> ScheduledAction:
    """Replace the deadline of a pending action (authorised policy only)."""
    if run_at.tzinfo is None:
        raise ValueError("run_at must be timezone-aware (UTC)")
    row = await _latest(session, action_type, entity_id)
    if row is None or row.status != "pending":
        raise InvalidActionStateError(details={"reason": "reschedule_requires_pending"})
    row.run_at = run_at
    row.original_run_at = run_at
    result = dict(row.result or {})
    history = list(result.get("reschedule_history") or [])
    history.append({"at": now.isoformat(), "reason": reason[:200]})
    result["reschedule_history"] = history[-10:]
    row.result = result
    return row


async def supersede(
    session: TransactionSession,
    *,
    action_type: str,
    entity_id: uuid.UUID,
    run_at: dt.datetime,
    payload: dict[str, Any] | None,
    reason: str,
    now: dt.datetime,
    registry: HandlerRegistry | None = None,
) -> ScheduleResult:
    """Replace a pending action with an authorized new generation.

    The original identity and history remain: the old row is cancelled with a
    ``superseded_by`` link and the replacement carries ``generation + 1`` and a
    new logical key. Cycles and self-references are impossible by construction
    (only pending rows supersede; the new row starts unlinked).
    """
    if run_at.tzinfo is None:
        raise ValueError("run_at must be timezone-aware (UTC)")
    old = await _latest(session, action_type, entity_id)
    if old is None or old.status != "pending" or old.superseded_by is not None:
        raise InvalidActionStateError(details={"reason": "supersede_requires_pending"})
    spec = BY_TYPE.get(action_type)
    if spec is None:
        raise UnknownActionTypeError(action_type)
    new_generation = old.generation + 1
    # Free the (action_type, entity_id) active-state uniqueness first: the old
    # generation leaves 'pending' before the new one is inserted, in the same
    # transaction (atomic supersession: either both or neither).
    outcome = _cancel_row(old, reason=f"superseded:{reason}"[:200], now=now)
    if outcome is not CancelResult.CANCELLED:  # pragma: no cover - guarded above
        raise InvalidActionStateError(details={"reason": "supersede_race"})
    await session.raw.flush()
    result = await schedule(
        session,
        action_type=action_type,
        entity_type=old.entity_type,
        entity_id=entity_id,
        run_at=run_at,
        registry=registry,
        payload=payload,
        generation=new_generation,
    )
    if not result.created:
        raise ActionConflictError(f"generation {new_generation} already exists for {action_type}")
    old.superseded_by = result.action.id
    return result


async def retry_failed(
    session: TransactionSession,
    *,
    action_id: uuid.UUID,
    reason: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
) -> ScheduledAction:
    """Audited operator retry of one terminal failure (Prompt 09 section 15).

    The original durable identity is preserved, previous attempt history is
    retained in ``result.retry_history`` and in the mandatory audit record, and
    uncertain external outcomes are rejected until they are reconciled. There
    is no retry-all command and no public execution endpoint.
    """
    row = await repository.lock_action(session, action_id)
    if row is None or row.status != "failed":
        raise InvalidActionStateError(details={"reason": "retry_requires_failed"})
    if row.error_class == FailureClass.UNCERTAIN_EXTERNAL.value:
        raise InvalidActionStateError(details={"reason": "uncertain_external_needs_reconciliation"})
    result = dict(row.result or {})
    history = list(result.get("retry_history") or [])
    history.append(
        {
            "at": now.isoformat(),
            "reason": reason[:200],
            "actor_id": str(actor_id) if actor_id else None,
            "prior_attempts": row.attempts,
            "prior_error_class": row.error_class,
            "prior_last_error": row.last_error,
        }
    )
    result["retry_history"] = history[-20:]
    row.result = result
    row.status = "pending"
    row.attempts = 0
    row.run_at = now
    row.error_class = None
    row.last_error = None
    row.lease_token = None
    row.lease_expires_at = None
    session.raw.add(
        AuditLog(
            actor_type="admin" if actor_id else "system",
            actor_id=actor_id,
            action="scheduler.action_retried",
            entity_type="scheduled_action",
            entity_id=row.id,
            reason=reason[:200],
            before={
                "status": "failed",
                "attempts": history[-1]["prior_attempts"],
                "error_class": history[-1]["prior_error_class"],
            },
            after={"status": "pending", "logical_key": row.logical_key},
        )
    )
    return row


def _truncate(detail: str) -> str:
    return detail[:MAX_ERROR_LENGTH]


async def complete_locked(
    row: ScheduledAction,
    *,
    result: HandlerResult,
    now: dt.datetime,
) -> None:
    """Record completion on an already-fenced, locked action row (Mode A).

    A business transition may cancel *the very timer that is executing it*
    (for example a silent auto-approval that also makes the remaining approval
    reminders moot). Because the row is fenced and locked by this transaction,
    no other writer can have cancelled it, so a populated ``cancelled_at`` here
    is always that self-cancel artifact. Completion wins — the business effect
    already committed — and the cancel fields are cleared so the row stays
    coherent with ``cancelled_state_coherent``; the artifact is recorded in the
    result instead of being silently lost.
    """
    payload = dict(result.result or {})
    if row.cancelled_at is not None:
        payload["timer_cancelled_during_execution"] = row.cancel_reason
        row.cancelled_at = None
        row.cancel_reason = None
    row.status = "done"
    row.completed_at = now
    row.result = payload
    row.last_error = None
    row.lease_token = None
    row.lease_expires_at = None


async def complete_claim(
    session: TransactionSession,
    claim: Claim,
    *,
    result: HandlerResult,
    now: dt.datetime,
) -> bool:
    """Fenced completion for self-managed handlers (Mode B).

    The claim's replay-stable state map is persisted with the result so a later
    generation (or an audit reader) can see which business operations ran.
    """
    row = await repository.lock_action(session, claim.action_id)
    if not _claim_is_current(row, claim, now=now):
        return False
    assert row is not None
    merged: dict[str, Any] = dict(result.result or {})
    if claim.state:
        merged["state"] = claim.state
    await complete_locked(
        row,
        result=HandlerResult(result=merged or None, noop=result.noop),
        now=now,
    )
    return True


def _claim_is_current(row: ScheduledAction | None, claim: Claim, *, now: dt.datetime) -> bool:
    return (
        row is not None
        and row.status == "running"
        and row.lease_token == claim.lease_token
        and row.fencing_token == claim.fencing_token
        and row.lease_expires_at is not None
        and row.lease_expires_at > now
        and row.cancelled_at is None
        and row.superseded_by is None
    )


def _terminal_class_for(
    failure_class: FailureClass, attempts: int, max_attempts: int
) -> str | None:
    if failure_class in {
        FailureClass.INVALID_PAYLOAD,
        FailureClass.UNSUPPORTED_HANDLER,
        FailureClass.DEFINITIVE_REJECTION,
        FailureClass.UNCERTAIN_EXTERNAL,
    }:
        return failure_class.value
    if attempts >= max_attempts:
        return FailureClass.EXHAUSTED.value
    return None


async def record_failure(
    session: TransactionSession,
    claim: Claim,
    *,
    failure_class: FailureClass,
    detail: str,
    now: dt.datetime,
    max_attempts: int,
) -> str:
    """Record one failed claim: retry with backoff or terminal failure.

    Returns ``"retry_scheduled"``, ``"failed"`` or ``"stale"``. The attempts
    budget was reserved at claim time, so a crash can never bypass it.
    """
    row = await repository.lock_action(session, claim.action_id)
    if not _claim_is_current(row, claim, now=now):
        return "stale"
    assert row is not None
    if claim.state:
        # Persist the replay-stable state map so a retry resumes where the
        # failed run left off instead of repeating completed operations.
        row.result = {**(row.result or {}), "state": claim.state}
    terminal = _terminal_class_for(failure_class, row.attempts, max_attempts)
    if terminal is not None:
        row.status = "failed"
        row.error_class = terminal
        row.last_error = _truncate(f"{failure_class.value}:{detail}")
        row.completed_at = now
        row.lease_token = None
        row.lease_expires_at = None
        return "failed"
    row.status = "pending"
    row.run_at = now + dt.timedelta(seconds=retry_delay_seconds(row.attempts))
    row.last_error = _truncate(f"{failure_class.value}:{detail}")
    row.lease_token = None
    row.lease_expires_at = None
    return "retry_scheduled"


APPROVAL_SLA_ACTIONS: tuple[tuple[str, int], ...] = (
    ("APPROVAL_QUEUE_SLA_20H", 20),
    ("APPROVAL_QUEUE_SLA_24H", 24),
)
RECONCILE_LIMIT = 50


async def reconcile_approval_sla(
    session: TransactionSession,
    *,
    now: dt.datetime,
    limit: int = RECONCILE_LIMIT,
    registry: HandlerRegistry | None = None,
) -> int:
    """Bounded idempotent reconciliation for pre-Prompt 09 submissions.

    Schedules the missing SLA actions for currently-submitted approval
    requests. Durable logical identity makes this safe to run repeatedly and
    concurrently; already-executed or cancelled occurrences are never
    recreated, and no historical alert is fabricated - an overdue submission
    gets one genuine current alert when its action executes.
    """
    from app.db.models.identity import ApprovalRequest

    rows = list(
        (
            await session.raw.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.state == "submitted")
                .order_by(ApprovalRequest.submitted_at, ApprovalRequest.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    scheduled = 0
    for row in rows:
        base = row.submitted_at or row.created_at
        for action_type, hours in APPROVAL_SLA_ACTIONS:
            result = await schedule(
                session,
                action_type=action_type,
                entity_type="approval_request",
                entity_id=row.id,
                run_at=base + dt.timedelta(hours=hours),
                registry=registry,
                payload={"submitted_at": base.isoformat()},
            )
            if result.created:
                scheduled += 1
    return scheduled


async def recover_expired(
    session: TransactionSession,
    *,
    now: dt.datetime,
    limit: int,
    max_attempts: int,
) -> tuple[int, list[ScheduledAction]]:
    """Recover abandoned claims (Part E11 step 5) within the attempt budget.

    Returns ``(requeued, exhausted)``. Exhausted abandoned claims become
    terminal ``failed`` rows for the caller to alert on; nothing is discarded.
    """
    rows = await repository.expired_running(session, now=now, limit=limit)
    requeued = 0
    exhausted: list[ScheduledAction] = []
    for row in rows:
        if row.attempts >= max_attempts:
            row.status = "failed"
            row.error_class = FailureClass.EXHAUSTED.value
            row.last_error = "lease_expired_attempts_exhausted"
            row.completed_at = now
            row.lease_token = None
            row.lease_expires_at = None
            exhausted.append(row)
            continue
        row.status = "pending"
        row.run_at = now + dt.timedelta(seconds=retry_delay_seconds(row.attempts))
        row.last_error = "lease_expired_requeued"
        row.lease_token = None
        row.lease_expires_at = None
        requeued += 1
    return requeued, exhausted
