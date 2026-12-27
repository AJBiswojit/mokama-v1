"""Binding F4/E6 tranche transitions and optional top-up funding."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select

from app.core.errors import Conflict, NotFound
from app.core.uow import TransactionSession
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import EscrowTranche, PaymentAccount
from app.db.models.work import HourlySession, WorkDay

TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING_FUNDING": frozenset({"FUNDED", "EXPIRED", "FAILED"}),
    "FUNDED": frozenset(
        {"RELEASING", "REFUNDING", "ON_HOLD_DISPUTE", "RELEASED", "REFUNDED", "PARTIALLY_RELEASED"}
    ),
    "RELEASING": frozenset(
        {
            "FUNDED",
            "REFUNDING",
            "RELEASED",
            "REFUNDED",
            "PARTIALLY_RELEASED",
            "FAILED",
            "ON_HOLD_DISPUTE",
        }
    ),
    "REFUNDING": frozenset(
        {
            "FUNDED",
            "RELEASING",
            "RELEASED",
            "REFUNDED",
            "PARTIALLY_RELEASED",
            "FAILED",
            "ON_HOLD_DISPUTE",
        }
    ),
    "PARTIALLY_RELEASED": frozenset(
        {"RELEASING", "REFUNDING", "RELEASED", "REFUNDED", "ON_HOLD_DISPUTE"}
    ),
    "ON_HOLD_DISPUTE": frozenset(
        {"FUNDED", "RELEASING", "REFUNDING", "RELEASED", "REFUNDED", "PARTIALLY_RELEASED"}
    ),
    "FAILED": frozenset({"PENDING_FUNDING", "FUNDED", "RELEASING", "REFUNDING"}),
    "EXPIRED": frozenset({"PENDING_FUNDING"}),
    "RELEASED": frozenset(),
    "REFUNDED": frozenset(),
}


async def transition(
    session: TransactionSession,
    tranche: EscrowTranche,
    target: str,
    *,
    actor_id: uuid.UUID | None = None,
) -> None:
    """Caller holds the tranche lock and commits any required postings in the same UOW."""
    from app.modules.payments.funding import audit

    if target not in TRANSITIONS or (
        target != tranche.status and target not in TRANSITIONS[tranche.status]
    ):
        raise Conflict(
            details={
                "reason": "invalid_tranche_transition",
                "current_status": tranche.status,
                "target_status": target,
            }
        )
    if target == tranche.status:
        return
    previous = tranche.status
    tranche.status = target
    await audit(
        session,
        "payment.tranche_transition",
        tranche.id,
        actor_id=actor_id,
        before={"status": previous},
        after={"status": target},
    )


async def topup(
    session: TransactionSession,
    *,
    job_id: uuid.UUID,
    actor_id: uuid.UUID,
    work_day_id: uuid.UUID | None,
    session_id: uuid.UUID | None,
    amount_paise: int,
    occurrence: str,
    now: dt.datetime,
) -> dict[str, Any]:
    from app.modules.jobs.service import authorize_employer
    from app.modules.payments.funding import order_for

    if (
        (work_day_id is None) == (session_id is None)
        or type(amount_paise) is not int
        or amount_paise <= 0
        or not 1 <= len(occurrence) <= 154
    ):
        raise Conflict(details={"reason": "invalid_topup_intent"})
    await authorize_employer(session, actor_id)
    job = await session.scalar(
        select(Job).where(Job.id == job_id, Job.employer_id == actor_id).with_for_update()
    )
    if job is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(
            BookingAssignment.job_id == job.id,
            BookingAssignment.status.in_(("booked", "in_progress")),
        )
        .with_for_update()
    )
    if assignment is None or assignment.payment_mode != "ESCROW" or assignment.provider != "mock":
        raise Conflict(details={"reason": "escrow_assignment_required"})
    account = await session.scalar(
        select(PaymentAccount).where(
            PaymentAccount.user_id == assignment.worker_id, PaymentAccount.provider == "mock"
        )
    )
    if account is None or account.kyc_status != "verified" or account.verified_at is None:
        raise Conflict(details={"reason": "provider_verified_payout_account_required"})
    if work_day_id is not None:
        unit = await session.scalar(
            select(WorkDay)
            .where(WorkDay.id == work_day_id, WorkDay.assignment_id == assignment.id)
            .with_for_update()
        )
    else:
        unit = await session.scalar(
            select(HourlySession)
            .where(HourlySession.id == session_id, HourlySession.assignment_id == assignment.id)
            .with_for_update()
        )
    if unit is None:
        raise NotFound()
    if unit.status in {"PAID", "CANCELLED", "DISPUTED"}:
        raise Conflict(details={"reason": "topup_work_unit_unavailable"})
    base = await session.scalar(
        select(EscrowTranche)
        .where(
            EscrowTranche.assignment_id == assignment.id,
            EscrowTranche.kind == ("day" if work_day_id else "hourly"),
            EscrowTranche.work_day_id == work_day_id
            if work_day_id
            else EscrowTranche.session_id == session_id,
        )
        .with_for_update()
    )
    if base is None or base.funded_at is None:
        raise Conflict(details={"reason": "base_tranche_not_funded"})
    key = f"topup:{occurrence}"
    tranche = await session.scalar(
        select(EscrowTranche)
        .where(EscrowTranche.assignment_id == assignment.id, EscrowTranche.occurrence_key == key)
        .with_for_update()
    )
    if tranche is not None and (
        tranche.amount_paise != amount_paise
        or tranche.work_day_id != work_day_id
        or tranche.session_id != session_id
    ):
        raise Conflict(details={"reason": "topup_identity_conflict"})
    if tranche is None:
        tranche = EscrowTranche(
            assignment_id=assignment.id,
            payment_mode="ESCROW",
            work_day_id=work_day_id,
            session_id=session_id,
            kind="topup",
            occurrence_key=key,
            amount_paise=amount_paise,
            platform_fee_paise=0,
            gateway_fee_paise=0,
            status="PENDING_FUNDING",
            funding_deadline=unit.scheduled_end_at,
            created_at=now,
            updated_at=now,
        )
        session.raw.add(tranche)
        await session.flush()
    if tranche.status == "FUNDED":
        return {"tranche_id": str(tranche.id), "status": "funded"}
    return await order_for(session, assignment=assignment, tranche=tranche, now=now)
