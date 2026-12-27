"""Payments console: read-only visibility and audited, gated manual settlement."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import func, select

from app.core.errors import Conflict, NotFound
from app.core.uow import TransactionSession
from app.db.models.identity import AdminActionApproval
from app.db.models.payments import (
    EscrowTranche,
    ReconciliationItem,
    ReconciliationRun,
)
from app.db.models.trust_ops import AuditLog
from app.modules.admin_auth import repository as admin_repo
from app.modules.admin_auth.audit import audit
from app.modules.admin_auth.permissions import PAYMENTS
from app.modules.admin_console import approvals
from app.modules.payments.funding import lock_tranche
from app.modules.payments.settlement import reserve, retry_operation

OPERATIONS = {"release": "payment.manual_release", "refund": "payment.manual_refund"}


def _payload(kind: str, amount: int, reason: str) -> dict[str, object]:
    return {"kind": kind, "amount_paise": amount, "reason": reason}


def _occurrence(kind: str, tranche: uuid.UUID, payload: dict[str, object]) -> str:
    digest = approvals.payload_digest(OPERATIONS[kind], tranche, payload)
    return f"manual:{digest}"


async def _authority(session: TransactionSession, actor: uuid.UUID) -> None:
    await approvals.current_approver(session, actor, PAYMENTS)


async def alerts(session: TransactionSession, *, actor: uuid.UUID) -> list[dict[str, Any]]:
    rows = (
        (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "payment.admin_alert",
                    AuditLog.after["admin_id"].astext == str(actor),
                )
                .order_by(AuditLog.created_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": str(row.id),
            "entity_id": str(row.entity_id),
            "details": row.after,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


async def stuck(session: TransactionSession, *, now: dt.datetime) -> list[dict[str, Any]]:
    rows = (
        (
            await session.execute(
                select(EscrowTranche)
                .where(
                    (
                        EscrowTranche.status.in_(("RELEASING", "REFUNDING"))
                        & (EscrowTranche.updated_at <= now - dt.timedelta(minutes=30))
                    )
                    | (
                        (EscrowTranche.status == "PENDING_FUNDING")
                        & EscrowTranche.funding_deadline.is_not(None)
                        & (EscrowTranche.funding_deadline < now)
                    )
                )
                .order_by(EscrowTranche.updated_at, EscrowTranche.id)
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": str(row.id),
            "assignment_id": str(row.assignment_id),
            "status": row.status,
            "amount_paise": row.amount_paise,
            "funding_deadline": row.funding_deadline.isoformat() if row.funding_deadline else None,
        }
        for row in rows
    ]


async def retry(
    session: TransactionSession,
    *,
    operation_id: uuid.UUID,
    actor: uuid.UUID,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    await _authority(session, actor)
    rows = await retry_operation(session, operation_id, actor=actor, now=now)
    audit(
        session,
        actor=actor,
        action="payment.admin_retry",
        entity="payment_operation",
        target=operation_id,
        now=now,
        reason=reason,
        after={"operations": [str(row.id) for row in rows]},
    )
    return {"operations": [str(row.id) for row in rows]}


async def manual(
    session: TransactionSession,
    *,
    tranche_id: uuid.UUID,
    kind: str,
    amount: int,
    reason: str,
    actor: uuid.UUID,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    if kind not in OPERATIONS or type(amount) is not int or amount <= 0 or not reason.strip():
        raise Conflict(details={"reason": "invalid_manual_financial_intent"})
    await admin_repo.lock_admin_changes(session)
    await _authority(session, actor)
    _, assignment, tranche = await lock_tranche(session, tranche_id)
    if assignment.payment_mode != "ESCROW":
        raise Conflict(details={"reason": "escrow_assignment_required"})
    if tranche.status == "ON_HOLD_DISPUTE":
        raise Conflict(details={"reason": "financial_dispute_freeze"})
    payload = _payload(kind, amount, reason)
    operation = OPERATIONS[kind]
    digest = approvals.payload_digest(operation, tranche.id, payload)
    existing = await session.scalar(
        select(AdminActionApproval)
        .where(
            AdminActionApproval.operation_type == operation,
            AdminActionApproval.target_id == tranche.id,
            AdminActionApproval.request_hash == digest,
        )
        .with_for_update()
    )
    if existing is not None:
        if existing.maker_admin_id != actor:
            raise Conflict(details={"reason": "financial_approval_identity_conflict"})
        return {
            "approval_id": str(existing.id),
            "state": existing.state,
            "requires_approval": existing.checker_admin_id is not None
            or existing.state in {"pending", "approved"},
        }
    cumulative = int(
        await session.scalar(
            select(func.coalesce(func.sum(AdminActionApproval.amount_paise), 0)).where(
                AdminActionApproval.related_assignment_id == assignment.id,
                AdminActionApproval.operation_type.in_(OPERATIONS.values()),
                AdminActionApproval.state.in_(("pending", "approved", "executed")),
                (AdminActionApproval.state != "pending") | (AdminActionApproval.expires_at > now),
            )
        )
        or 0
    )
    threshold = int(await settings.get("MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE"))
    approval = approvals.propose(
        session,
        operation=operation,
        target_type="escrow_tranche",
        target=tranche.id,
        payload=payload,
        maker=actor,
        reason=reason,
        now=now,
        amount_paise=amount,
        related_assignment_id=assignment.id,
    )
    if amount >= threshold or cumulative + amount >= threshold:
        await session.flush()
        audit(
            session,
            actor=actor,
            action="payment.manual_proposed",
            entity="escrow_tranche",
            target=tranche.id,
            now=now,
            reason=reason,
            after={"kind": kind, "amount_paise": amount, "approval_id": str(approval.id)},
        )
        return {"approval_id": str(approval.id), "state": "pending", "requires_approval": True}
    # Below threshold there is no checker transition: persist the direct decision
    # as executed from its first INSERT; guarded updates require a checker.
    approval.state = "executed"
    approval.executed_by = actor
    approval.executed_at = now
    result = await reserve(
        session,
        tranche_id=tranche.id,
        kind=kind.upper(),
        amount_paise=amount,
        occurrence=_occurrence(kind, tranche.id, payload),
        actor_id=actor,
        now=now,
    )
    await session.flush()
    audit(
        session,
        actor=actor,
        action="payment.manual_executed",
        entity="escrow_tranche",
        target=tranche.id,
        now=now,
        reason=reason,
        after={
            "kind": kind,
            "amount_paise": amount,
            "approval_id": str(approval.id),
            "operations": [str(row.id) for row in result],
        },
    )
    return {
        "approval_id": str(approval.id),
        "state": "executed",
        "requires_approval": False,
        "operations": [str(row.id) for row in result],
    }


async def decision(
    session: TransactionSession,
    *,
    approval_id: uuid.UUID,
    kind: str,
    amount: int,
    reason: str,
    actor: uuid.UUID,
    action: str,
    now: dt.datetime,
) -> dict[str, Any]:
    if kind not in OPERATIONS or action not in {"approve", "reject", "execute"}:
        raise Conflict(details={"reason": "invalid_manual_approval"})
    await admin_repo.lock_admin_changes(session)
    await _authority(session, actor)
    peek = await session.scalar(
        select(AdminActionApproval.target_id).where(
            AdminActionApproval.id == approval_id,
            AdminActionApproval.operation_type == OPERATIONS[kind],
        )
    )
    if peek is None:
        raise NotFound()
    _, assignment, tranche = await lock_tranche(session, peek)
    payload = _payload(kind, amount, reason)
    approval = await approvals.bound_approval(
        session,
        approval_id,
        operation=OPERATIONS[kind],
        target=tranche.id,
        payload=payload,
        state="approved" if action == "execute" else "pending",
        now=now,
    )
    if action == "execute":
        if tranche.status == "ON_HOLD_DISPUTE":
            raise Conflict(details={"reason": "financial_dispute_freeze"})
        await approvals.consume(session, approval, actor, PAYMENTS, now)
        result = await reserve(
            session,
            tranche_id=tranche.id,
            kind=kind.upper(),
            amount_paise=amount,
            occurrence=_occurrence(kind, tranche.id, payload),
            actor_id=actor,
            now=now,
        )
    else:
        await approvals.check(session, approval, actor, PAYMENTS, accept=action == "approve")
        result = []
    audit(
        session,
        actor=actor,
        action=f"payment.manual_{action}",
        entity="escrow_tranche",
        target=tranche.id,
        now=now,
        reason=reason,
        after={
            "approval_id": str(approval.id),
            "state": approval.state,
            "assignment_id": str(assignment.id),
            "operations": [str(row.id) for row in result],
        },
    )
    return {
        "approval_id": str(approval.id),
        "state": approval.state,
        "operations": [str(row.id) for row in result],
    }


async def reconciliation(
    session: TransactionSession, *, run_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    if run_id is None:
        rows = (
            (
                await session.execute(
                    select(ReconciliationRun).order_by(ReconciliationRun.run_date.desc()).limit(100)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": str(row.id),
                "run_date": row.run_date.isoformat(),
                "status": row.status,
                "matched": row.matched,
                "mismatched": row.mismatched,
            }
            for row in rows
        ]
    items = (
        (
            await session.execute(
                select(ReconciliationItem)
                .where(ReconciliationItem.run_id == run_id)
                .order_by(ReconciliationItem.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": str(row.id),
            "type": row.item_type,
            "tranche_id": str(row.tranche_id) if row.tranche_id else None,
            "details": row.details,
        }
        for row in items
    ]
