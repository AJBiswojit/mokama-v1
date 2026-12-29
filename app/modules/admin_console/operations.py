"""Prompt 18 admin operations cores: user lifecycle, job moderation and
admin force-close with cumulative-exposure maker-checker (D-18-A/B/G).

Every core runs inside the caller's transaction (``UnitOfWork`` or the HTTP
idempotency wrapper), locks its target row first, writes the audit row in the
same transaction, and never commits independently — the same discipline as
``payments.admin`` and the Prompt 06 review cores.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict, Forbidden, NotFound
from app.core.uow import TransactionSession
from app.db.models.identity import (
    AdminActionApproval,
    AuthSession,
    User,
    UserRoleAssignment,
)
from app.db.models.jobs import BookingAssignment, Job, JobStatusEvent
from app.db.models.payments import EscrowTranche, ExternalPaymentRecord, PaymentOperation
from app.db.models.trust_ops import OutboxEvent
from app.modules.admin_auth import repository as admin_repo
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.permissions import JOBS_FORCE_CLOSE
from app.modules.admin_console import approvals
from app.modules.jobs.state import Transition, edge_for, occurrence_key
from app.modules.payments.cancellation import cancel_with_settlement, force_close_exposure
from app.modules.payments.funding import cancel_action

FORCE_CLOSE_OPERATION = "admin_job_force_close"
_CUMULATIVE_OPERATIONS = (
    FORCE_CLOSE_OPERATION,
    "payment.manual_release",
    "payment.manual_refund",
)


def _force_close_payload(reason: str, mode: str) -> dict[str, object]:
    return {"reason": reason, "settlement_mode": mode}


async def _lock_user(session: TransactionSession, user_id: uuid.UUID) -> User:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None or user.deleted_at is not None or user.status == "deleted":
        raise NotFound()
    return cast("User", user)


async def _revoke_sessions(
    session: TransactionSession, user_id: uuid.UUID, now: dt.datetime, reason: str
) -> None:
    await session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now, revoke_reason=reason)
    )


async def suspend_user(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    user_id: uuid.UUID,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Suspend with session revocation, audit and the suspended notification."""
    user = await _lock_user(session, user_id)
    if user.status == "suspended":
        raise Conflict(details={"reason": "user_already_suspended"})
    before = user.status
    user.status = "suspended"
    user.status_reason = reason
    user.status_changed_at = now
    user.status_changed_by = actor
    user.updated_at = now
    await _revoke_sessions(session, user_id, now, "admin_suspended")
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=f"account.suspended:{user_id}:{now.isoformat()}",
            event_type="account.suspended",
            aggregate_type="user",
            aggregate_id=user_id,
            payload={"user_id": str(user_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )
    audit(
        session,
        actor=actor,
        action="admin.user_suspended",
        entity="user",
        target=user_id,
        now=now,
        reason=reason,
        before={"status": before},
        after={"status": "suspended"},
    )
    await session.flush()
    return {"id": str(user_id), "status": user.status}


async def restore_user(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    user_id: uuid.UUID,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Restore a suspended account (D-18-G status derivation)."""
    user = await _lock_user(session, user_id)
    if user.status != "suspended":
        raise Conflict(details={"reason": "user_not_suspended"})
    has_active_role = await session.scalar(
        select(
            exists().where(
                UserRoleAssignment.user_id == user_id,
                UserRoleAssignment.role_status == "active",
            )
        )
    )
    restored = "active" if has_active_role else "phone_verified"
    user.status = restored
    user.status_reason = None
    user.status_changed_at = now
    user.status_changed_by = actor
    user.updated_at = now
    audit(
        session,
        actor=actor,
        action="admin.user_restored",
        entity="user",
        target=user_id,
        now=now,
        reason=reason,
        before={"status": "suspended"},
        after={"status": restored},
    )
    await session.flush()
    return {"id": str(user_id), "status": restored}


async def _pending_money(session: TransactionSession, user_id: uuid.UUID) -> bool:
    """True while any assignment the user is party to still holds money."""
    held_tranche = await session.scalar(
        select(
            exists().where(
                EscrowTranche.assignment_id.in_(
                    select(BookingAssignment.id).where(
                        (BookingAssignment.worker_id == user_id)
                        | (BookingAssignment.employer_id == user_id)
                    )
                ),
                EscrowTranche.status.in_(("FUNDED", "RELEASING", "REFUNDING", "ON_HOLD_DISPUTE")),
                EscrowTranche.amount_paise
                - EscrowTranche.released_to_worker_paise
                - EscrowTranche.refunded_to_employer_paise
                > 0,
            )
        )
    )
    if held_tranche:
        return True
    pending_operation = await session.scalar(
        select(
            exists().where(
                PaymentOperation.assignment_id.in_(
                    select(BookingAssignment.id).where(
                        (BookingAssignment.worker_id == user_id)
                        | (BookingAssignment.employer_id == user_id)
                    )
                ),
                PaymentOperation.status.notin_(("CONFIRMED", "FAILED")),
            )
        )
    )
    if pending_operation:
        return True
    outstanding = await session.scalar(
        select(
            exists().where(
                ExternalPaymentRecord.assignment_id.in_(
                    select(BookingAssignment.id).where(
                        (BookingAssignment.worker_id == user_id)
                        | (BookingAssignment.employer_id == user_id)
                    )
                ),
                ExternalPaymentRecord.balance_paise > 0,
            )
        )
    )
    return bool(outstanding)


async def delete_user(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    user_id: uuid.UUID,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Soft-delete (D-18-G); refused while money is pending for the user."""
    user = await _lock_user(session, user_id)
    if await _pending_money(session, user_id):
        raise Conflict(details={"reason": "pending_money"})
    before = user.status
    user.status = "deleted"
    user.deleted_at = now
    user.status_reason = reason
    user.status_changed_at = now
    user.status_changed_by = actor
    user.updated_at = now
    await _revoke_sessions(session, user_id, now, "admin_deleted")
    audit(
        session,
        actor=actor,
        action="admin.user_deleted",
        entity="user",
        target=user_id,
        now=now,
        reason=reason,
        before={"status": before},
        after={"status": "deleted"},
    )
    await session.flush()
    return {"id": str(user_id), "status": "deleted"}


async def set_job_hidden(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    job_id: uuid.UUID,
    hidden: bool,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Hide/unhide moderation toggle (is_hidden jobs are owner-only)."""
    job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise NotFound()
    before = job.is_hidden
    job.is_hidden = hidden
    job.version += 1
    job.updated_at = now
    audit(
        session,
        actor=actor,
        action="admin.job_hidden" if hidden else "admin.job_unhidden",
        entity="job",
        target=job_id,
        now=now,
        reason=reason,
        before={"is_hidden": before},
        after={"is_hidden": hidden},
    )
    await session.flush()
    return {"id": str(job_id), "is_hidden": hidden}


async def _execute_force_close(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    job_id: uuid.UUID,
    reason: str,
    mode: str,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    """Run the settlement (booked jobs) or the listing cancellation."""
    assignment = await session.scalar(
        select(BookingAssignment.id).where(
            BookingAssignment.job_id == job_id,
            BookingAssignment.status.in_(("accepted_awaiting_funding", "booked", "in_progress")),
        )
    )
    if assignment is None:
        job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None:
            raise NotFound()
        previous = job.status
        edge = edge_for(Transition.ADMIN_FORCE_CLOSE, previous)
        job.status = edge.to_status
        job.cancelled_by = "admin"
        job.cancel_reason = reason
        job.cancelled_at = now
        job.version += 1
        job.updated_at = now
        session.raw.add(
            JobStatusEvent(
                job_id=job.id,
                from_status=previous,
                to_status=edge.to_status,
                actor_type="admin",
                actor_id=actor,
                reason=f"admin_force_close:{reason}",
                occurrence_key=occurrence_key(Transition.ADMIN_FORCE_CLOSE, job.id, "listing"),
                created_at=now,
            )
        )
        await cancel_action(session, "JOB_EXPIRE", job_id, now)
        audit(
            session,
            actor=actor,
            action="admin.job_force_close_executed",
            entity="job",
            target=job_id,
            now=now,
            reason=reason,
            after={"operations": [], "settlement_mode": mode, "listing_only": True},
        )
        return {"operations": [], "assignment_id": None}
    result = await cancel_with_settlement(
        session,
        job_id=job_id,
        actor=actor,
        worker_cancel=False,
        reason=reason,
        now=now,
        settings=settings,
        admin_force_close=True,
        settlement_mode=mode,
    )
    return {
        "operations": list(result["operations"]),
        "assignment_id": str(result["assignment_id"]),
    }


async def force_close_propose(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    job_id: uuid.UUID,
    reason: str,
    mode: str,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    """Propose a force-close; execute immediately below the cumulative gate."""
    await admin_repo.lock_admin_changes(session)
    actor_row = await approvals.current_approver(session, actor, JOBS_FORCE_CLOSE)
    job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise NotFound()
    if job.status in {"CANCELLED", "COMPLETED", "EXPIRED"}:
        raise Conflict(details={"reason": "job_not_force_closeable"})
    payload = _force_close_payload(reason, mode)
    digest = approvals.payload_digest(FORCE_CLOSE_OPERATION, job_id, payload)
    existing = await session.scalar(
        select(AdminActionApproval)
        .where(
            AdminActionApproval.operation_type == FORCE_CLOSE_OPERATION,
            AdminActionApproval.target_id == job_id,
            AdminActionApproval.request_hash == digest,
        )
        .with_for_update()
    )
    if existing is not None:
        if existing.maker_admin_id != actor:
            raise Conflict(details={"reason": "force_close_approval_identity_conflict"})
        return {
            "approval_id": str(existing.id),
            "state": existing.state,
            "requires_approval": existing.state in {"pending", "approved"},
            "exposure_paise": int(existing.amount_paise or 0),
            "operations": [],
        }
    exposure, assignment_id = await force_close_exposure(
        session, job_id=job_id, settlement_mode=mode, now=now
    )
    cumulative = 0
    if assignment_id is not None:
        cumulative = int(
            await session.scalar(
                select(func.coalesce(func.sum(AdminActionApproval.amount_paise), 0)).where(
                    AdminActionApproval.related_assignment_id == assignment_id,
                    AdminActionApproval.operation_type.in_(_CUMULATIVE_OPERATIONS),
                    AdminActionApproval.state.in_(("pending", "approved", "executed")),
                    (AdminActionApproval.state != "pending")
                    | (AdminActionApproval.expires_at > now),
                )
            )
            or 0
        )
    threshold = int(await settings.get("MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE"))
    approval = approvals.propose(
        session,
        operation=FORCE_CLOSE_OPERATION,
        target_type="job",
        target=job_id,
        payload=payload,
        maker=actor,
        reason=reason,
        now=now,
        amount_paise=exposure,
        related_assignment_id=assignment_id,
    )
    # §3: a financial force-close (positive exposure) is super_admin-only.
    # A moderator maker never executes positive exposure directly at any
    # amount — the proposal always routes to a super_admin checker. The
    # threshold/cumulative gate above remains the anti-splitting backstop
    # for super_admin makers; zero-exposure closes stay executable by any
    # JOBS_FORCE_CLOSE holder below the cumulative gate.
    if (
        exposure >= threshold
        or cumulative + exposure >= threshold
        or (exposure > 0 and actor_row.role != "super_admin")
    ):
        await session.flush()
        audit(
            session,
            actor=actor,
            action="admin.job_force_close_proposed",
            entity="job",
            target=job_id,
            now=now,
            reason=reason,
            after={
                "approval_id": str(approval.id),
                "exposure_paise": exposure,
                "settlement_mode": mode,
            },
        )
        return {
            "approval_id": str(approval.id),
            "state": "pending",
            "requires_approval": True,
            "exposure_paise": exposure,
            "operations": [],
        }
    # Only super_admins (any exposure below the cumulative gate) and
    # moderators at exactly zero exposure reach here: no checker transition
    # exists on this path, so persist the direct decision as executed from
    # its first INSERT (payments.admin parity).
    approval.state = "executed"
    approval.executed_by = actor
    approval.executed_at = now
    executed = await _execute_force_close(
        session, actor=actor, job_id=job_id, reason=reason, mode=mode, now=now, settings=settings
    )
    audit(
        session,
        actor=actor,
        action="admin.job_force_close_executed",
        entity="job",
        target=job_id,
        now=now,
        reason=reason,
        after={
            "approval_id": str(approval.id),
            "exposure_paise": exposure,
            "settlement_mode": mode,
            "operations": executed["operations"],
        },
    )
    await session.flush()
    return {
        "approval_id": str(approval.id),
        "state": "executed",
        "requires_approval": False,
        "exposure_paise": exposure,
        "operations": executed["operations"],
    }


async def force_close_decision(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    approval_id: uuid.UUID,
    action: str,
    reason: str,
    mode: str,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    """Checker approve/reject, then execute — the payments.admin pattern."""
    if action not in {"approve", "reject", "execute"}:
        raise Conflict(details={"reason": "invalid_force_close_approval"})
    await admin_repo.lock_admin_changes(session)
    actor_row = await approvals.current_approver(session, actor, JOBS_FORCE_CLOSE)
    peek = await session.scalar(
        select(AdminActionApproval.target_id).where(
            AdminActionApproval.id == approval_id,
            AdminActionApproval.operation_type == FORCE_CLOSE_OPERATION,
        )
    )
    if peek is None:
        raise NotFound()
    payload = _force_close_payload(reason, mode)
    approval = await approvals.bound_approval(
        session,
        approval_id,
        operation=FORCE_CLOSE_OPERATION,
        target=peek,
        payload=payload,
        state="approved" if action == "execute" else "pending",
        now=now,
    )
    # §3: approve/reject/execute of a financial (positive-exposure)
    # force-close are super_admin-only — a moderator neither checks nor
    # executes money-committing settlements, whatever the threshold.
    if int(approval.amount_paise or 0) > 0 and actor_row.role != "super_admin":
        raise Forbidden()
    operations: list[Any] = []
    if action == "execute":
        if actor == approval.maker_admin_id:
            # The maker proposed the settlement; a different admin executes it
            # (approvals.check already bars maker self-approval).
            raise Forbidden()
        await approvals.consume(session, approval, actor, JOBS_FORCE_CLOSE, now)
        executed = await _execute_force_close(
            session,
            actor=actor,
            job_id=peek,
            reason=reason,
            mode=mode,
            now=now,
            settings=settings,
        )
        operations = executed["operations"]
    else:
        await approvals.check(
            session, approval, actor, JOBS_FORCE_CLOSE, accept=action == "approve"
        )
    audit(
        session,
        actor=actor,
        action=f"admin.job_force_close_{action}",
        entity="job",
        target=peek,
        now=now,
        reason=reason,
        after={"approval_id": str(approval.id), "state": approval.state},
    )
    await session.flush()
    return {
        "approval_id": str(approval.id),
        "state": approval.state,
        "operations": operations,
    }


__all__ = [
    "FORCE_CLOSE_OPERATION",
    "delete_user",
    "force_close_decision",
    "force_close_propose",
    "restore_user",
    "set_job_hidden",
    "suspend_user",
]
