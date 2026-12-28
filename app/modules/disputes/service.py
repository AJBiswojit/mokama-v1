"""Prompt 17 disputes and adjudication service.

Binding rules (owner decisions OD-1..OD-12 + corrections A-F, recorded as
D-17-* in docs/DECISIONS.md):

* FINANCIAL disputes are unit-scoped (work_day/hourly_session through the
  immutable assignment), freeze only *available* captured funds, and are the
  only dispute kind that moves a unit into DISPUTED. COMPLAINTs never freeze,
  never reverse settled operations and never change unit status.
* Adjudication percentages apply to the *eligible adjudicable amount* after
  protected obligations (OD-1/OD-4/OD-5). Protected amounts — prior confirmed
  worker receipts, committed worker-directed operations still in flight, the
  record-proven earned-wage floor, statutory wage floors when configured and
  recorded D-16-O guarantees — can never be allocated away by a decision.
* NEUTRAL requires an explicit worker percentage whenever money is
  adjudicable; there is no implicit 50/50 (OD-2). Fault is an explicit
  finding, never inferred from the payout split.
* Decision execution, maker-checker gating, Honour, timers, audit and outbox
  all commit in the caller's transaction; provider calls stay outside it
  (correction C). RECORD_ONLY decisions record obligations only — receipts
  still require the counterparty confirmation path (correction B).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict, Forbidden, NotFound, ServiceUnavailable, ValidationFailed
from app.core.idempotency import canonical_body
from app.core.images import MAX_INPUT_BYTES, sanitize_evidence_image
from app.core.security import sha256_hex
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.disputes import Dispute, DisputeAllocation, DisputeEvidence, DisputeMessage
from app.db.models.identity import AdminActionApproval, AdminUser, File
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentRecord,
    PaymentOperation,
)
from app.db.models.trust_ops import AuditLog, OutboxEvent, ScheduledAction
from app.db.models.work import HourlySession, HourlySessionEvent, WorkDay, WorkDayEvent
from app.modules.admin_auth import repository as admin_repo
from app.modules.admin_auth.audit import audit as admin_audit
from app.modules.admin_auth.permissions import DISPUTES
from app.modules.admin_console import approvals
from app.modules.disputes.schemas import AdminDecide
from app.modules.payments.policy import hourly_amount, split
from app.modules.payments.settlement import capacity
from app.modules.scheduler import service as scheduler

MAX_EVIDENCE_PER_PARTY = 5
OPEN_STATUSES = ("OPEN", "AWAITING_RESPONSE", "UNDER_REVIEW", "ESCALATED")
DECISION_OPERATION = "dispute.decision"
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
_COMMITTED_OP_STATUSES = ("REQUESTED", "SUBMITTED", "UNKNOWN", "CONFIRMED")


# ---------------------------------------------------------------------------
# Small durable-write helpers (caller's transaction)
# ---------------------------------------------------------------------------


async def _setting_int(settings: Any, key: str, default: int) -> int:
    try:
        value = await settings.get(key)
    except Exception:
        return default
    return default if value is None else int(value)


def _audit(
    session: TransactionSession,
    action: str,
    entity_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
    actor_type: str = "user",
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    entity_type: str = "dispute",
) -> None:
    session.raw.add(
        AuditLog(
            actor_type=actor_type,
            actor_id=actor_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before=before,
            after=after,
        )
    )


async def _notify(
    session: TransactionSession,
    event_type: str,
    dispute_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    now: dt.datetime,
    key_suffix: str = "v1",
) -> None:
    key = f"{event_type}:{dispute_id}:{user_id}:{key_suffix}"
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type=event_type,
            aggregate_type="dispute",
            aggregate_id=dispute_id,
            payload={"user_id": str(user_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )


async def alert_admins(
    session: TransactionSession,
    *,
    dispute: Dispute,
    kind: str,
    now: dt.datetime,
    admin_ids: list[uuid.UUID] | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Durable, deduplicated admin alert rows (OD-11 alert surface).

    Rows live in the audit log with a stable per-admin reason identity —
    the same pattern as ``payments.funding.admin_alert`` — and are retrieved
    through the authenticated ``GET /admin/disputes/alerts`` endpoint.
    """
    if admin_ids is None:
        admin_ids = list(
            (
                await session.execute(
                    select(AdminUser.id).where(
                        AdminUser.role.in_(("moderator", "super_admin")),
                        AdminUser.status == "active",
                    )
                )
            )
            .scalars()
            .all()
        )
    for admin_id in admin_ids:
        reason = f"dispute_alert:{kind}:{dispute.id}:{admin_id}"
        if details and details.get("dedupe"):
            reason += f":{details['dedupe']}"
        exists = await session.scalar(
            select(AuditLog.id).where(
                AuditLog.action == "dispute.admin_alert", AuditLog.reason == reason
            )
        )
        if exists is not None:
            continue
        after: dict[str, Any] = {
            "admin_id": str(admin_id),
            "kind": kind,
            "dispute_id": str(dispute.id),
            "status": dispute.status,
        }
        if details:
            after.update({k: v for k, v in details.items() if k != "dedupe"})
        session.raw.add(
            AuditLog(
                actor_type="system",
                actor_id=None,
                action="dispute.admin_alert",
                entity_type="dispute",
                entity_id=dispute.id,
                reason=reason,
                after=after,
                created_at=now,
            )
        )


async def _sla_alert_targets(session: TransactionSession, dispute: Dispute) -> list[uuid.UUID]:
    if dispute.assigned_admin_id is not None:
        return [dispute.assigned_admin_id]
    return list(
        (
            await session.execute(
                select(AdminUser.id).where(
                    AdminUser.role.in_(("moderator", "super_admin")),
                    AdminUser.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )


# ---------------------------------------------------------------------------
# Locking and snapshot computation
# ---------------------------------------------------------------------------


async def _lock_chain(
    session: TransactionSession, unit_type: str, unit_id: uuid.UUID
) -> tuple[Job, BookingAssignment, Any]:
    """Lock job -> assignment -> work unit (the established global order)."""
    model = WorkDay if unit_type == "work_day" else HourlySession
    peek_row = (
        await session.execute(select(model.job_id, model.assignment_id).where(model.id == unit_id))
    ).one_or_none()
    if peek_row is None:
        raise NotFound()
    job_id, assignment_id = peek_row
    job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == assignment_id).with_for_update()
    )
    unit = await session.scalar(select(model).where(model.id == unit_id).with_for_update())
    if job is None or assignment is None or unit is None:  # pragma: no cover - FK guarantees
        raise NotFound()
    return job, assignment, unit


async def _lock_dispute(session: TransactionSession, dispute_id: uuid.UUID) -> Dispute:
    dispute_row: Dispute | None = await session.scalar(
        select(Dispute).where(Dispute.id == dispute_id).with_for_update()
    )
    if dispute_row is None:
        raise NotFound()
    return dispute_row


async def _record_for_unit(
    session: TransactionSession, unit_type: str, unit_id: uuid.UUID, *, lock: bool = False
) -> ExternalPaymentRecord | None:
    """The primary RECORD_ONLY obligation for a unit (supplements excluded)."""
    stmt = select(ExternalPaymentRecord).where(
        ExternalPaymentRecord.work_day_id == unit_id
        if unit_type == "work_day"
        else ExternalPaymentRecord.session_id == unit_id,
        ExternalPaymentRecord.kind == "primary",
    )
    if lock:
        stmt = stmt.with_for_update()
    record: ExternalPaymentRecord | None = await session.scalar(stmt)
    return record


async def _records_for_unit(
    session: TransactionSession, unit_type: str, unit_id: uuid.UUID, *, lock: bool = False
) -> list[ExternalPaymentRecord]:
    """All RECORD_ONLY records for a unit: primary first, then supplements."""
    stmt = select(ExternalPaymentRecord).where(
        ExternalPaymentRecord.work_day_id == unit_id
        if unit_type == "work_day"
        else ExternalPaymentRecord.session_id == unit_id
    )
    if lock:
        stmt = stmt.with_for_update()
    rows = list((await session.execute(stmt)).scalars().all())
    rows.sort(
        key=lambda r: (
            0 if r.kind == "primary" else 1,
            r.created_at.isoformat() if r.created_at else "",
            str(r.id),
        )
    )
    return rows


@dataclass
class TrancheBasis:
    tranche: EscrowTranche
    captured: int
    confirmed_worker: int
    committed_worker: int
    confirmed_employer: int
    committed_employer: int

    @property
    def available(self) -> int:
        return (
            self.captured
            - self.confirmed_worker
            - self.committed_worker
            - self.confirmed_employer
            - self.committed_employer
        )


@dataclass
class Snapshot:
    basis: str  # ESCROW | RECORD_ONLY
    assignment: BookingAssignment
    unit: Any
    unit_type: str  # work_day | session
    gross: int  # record-proven gross entitlement basis
    floor: int  # protected earned-wage floor (unit level)
    tranches: list[TrancheBasis] = field(default_factory=list)
    record: ExternalPaymentRecord | None = None
    # All RECORD_ONLY records for the unit, primary first, then cancellation
    # supplements in creation order. ``record`` remains the primary.
    records: list[ExternalPaymentRecord] = field(default_factory=list)
    worker_secured: int = 0  # confirmed + committed worker-directed
    available_total: int = 0
    floor_remaining: int = 0
    eligible_total: int = 0

    @property
    def captured_total(self) -> int:
        return sum(t.captured for t in self.tranches)


async def _gross_and_floor(
    session: TransactionSession,
    unit: Any,
    unit_type: str,
    settings: Any,
    *,
    effective_status: str | None = None,
) -> tuple[int, int]:
    """(gross entitlement, protected earned floor) from *records only*.

    Missing attendance/clock-out proves nothing and never invents wages
    (OD-4). Statutory floors apply only when configured; NULL setting means
    no authoritative floor and nothing is invented.
    """
    # A unit under a financial dispute sits in DISPUTED; the earned floor is
    # proven by the status it held when the dispute froze it.
    status = effective_status or unit.status
    if unit_type == "work_day":
        gross = max(0, int(unit.agreed_wage_paise) + int(unit.wage_adjustment_paise))
        floor = gross if status in {"WORK_FINISHED", "APPROVED", "AUTO_APPROVED"} else 0
        statutory = await settings.get("WAGE_FLOOR_PER_DAY_PAISE")
        if floor > 0 and statutory is not None:
            floor = max(floor, min(gross, int(statutory)))
        return gross, floor
    # hourly
    from app.modules.work.hourly_lifecycle import cancellation_obligation_paise

    payable_earned = 0
    if unit.clock_out_at is not None and unit.payable_minutes is not None:
        payable_earned = hourly_amount(int(unit.rate_per_hour_paise), int(unit.payable_minutes))
    if status in {"APPROVED", "AUTO_APPROVED"} and unit.final_amount_paise is not None:
        base = int(unit.final_amount_paise)
    else:
        base = payable_earned
    obligation = await cancellation_obligation_paise(session, unit.id)
    floor = max(base, obligation)
    statutory_hour = await settings.get("WAGE_FLOOR_PER_HOUR_PAISE")
    if (
        statutory_hour is not None
        and unit.payable_minutes is not None
        and unit.clock_out_at is not None
    ):
        floor = max(floor, hourly_amount(int(statutory_hour), int(unit.payable_minutes)))
    return floor, floor


async def _tranche_basis_locked(
    session: TransactionSession, unit_type: str, unit_id: uuid.UUID
) -> list[TrancheBasis]:
    stmt = (
        select(EscrowTranche)
        .where(
            EscrowTranche.work_day_id == unit_id
            if unit_type == "work_day"
            else EscrowTranche.session_id == unit_id
        )
        .order_by(EscrowTranche.created_at, EscrowTranche.id)
    )
    tranches = list((await session.execute(stmt)).scalars().all())
    result: list[TrancheBasis] = []
    for tranche in tranches:
        await session.scalar(
            select(EscrowTranche.id).where(EscrowTranche.id == tranche.id).with_for_update()
        )
        captured, _reserved = await capacity(session, tranche.id)
        ops = list(
            (
                await session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche.id)
                )
            )
            .scalars()
            .all()
        )
        confirmed_worker = sum(
            int(o.confirmed_amount_paise or 0)
            for o in ops
            if o.kind == "RELEASE" and o.status == "CONFIRMED"
        )
        committed_worker = sum(
            o.requested_amount_paise
            for o in ops
            if o.kind == "RELEASE" and o.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"}
        )
        confirmed_employer = sum(
            int(o.confirmed_amount_paise or 0)
            for o in ops
            if o.kind == "REFUND" and o.status == "CONFIRMED"
        )
        committed_employer = sum(
            o.requested_amount_paise
            for o in ops
            if o.kind == "REFUND" and o.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"}
        )
        result.append(
            TrancheBasis(
                tranche=tranche,
                captured=captured,
                confirmed_worker=confirmed_worker,
                committed_worker=committed_worker,
                confirmed_employer=confirmed_employer,
                committed_employer=committed_employer,
            )
        )
    return result


async def compute_snapshot(
    session: TransactionSession,
    assignment: BookingAssignment,
    unit: Any,
    unit_type: str,
    settings: Any,
    *,
    lock_record: bool = False,
    pre_dispute_state: str | None = None,
) -> Snapshot:
    gross, floor = await _gross_and_floor(
        session,
        unit,
        unit_type,
        settings,
        effective_status=pre_dispute_state if unit.status == "DISPUTED" else None,
    )
    if assignment.payment_mode == "RECORD_ONLY":
        records = await _records_for_unit(session, unit_type, unit.id, lock=lock_record)
        record = records[0] if records else None
        confirmed = sum(int(r.confirmed_total_paise) for r in records)
        balance = sum(int(r.balance_paise) for r in records) if records else gross
        basis_gross = sum(int(r.agreed_due_paise) for r in records) if records else gross
        floor_remaining = min(max(0, floor - confirmed), balance)
        return Snapshot(
            basis="RECORD_ONLY",
            assignment=assignment,
            unit=unit,
            unit_type=unit_type,
            gross=basis_gross,
            floor=floor,
            record=record,
            records=records,
            worker_secured=confirmed,
            available_total=balance,
            floor_remaining=floor_remaining,
            eligible_total=balance - floor_remaining,
        )
    tranches = await _tranche_basis_locked(session, unit_type, unit.id)
    available_total = sum(t.available for t in tranches)
    secured = sum(t.confirmed_worker + t.committed_worker for t in tranches)
    floor_remaining = min(max(0, floor - secured), available_total)
    return Snapshot(
        basis="ESCROW",
        assignment=assignment,
        unit=unit,
        unit_type=unit_type,
        gross=gross,
        floor=floor,
        tranches=tranches,
        worker_secured=secured,
        available_total=available_total,
        floor_remaining=floor_remaining,
        eligible_total=available_total - floor_remaining,
    )


def decision_worker_pct(decision: str, body: Any) -> int:
    if decision == "FAVOUR_WORKER":
        return 100
    if decision == "FAVOUR_EMPLOYER":
        return 0
    if decision == "SPLIT":
        return int(body.split_worker_pct)
    return int(body.neutral_worker_pct)


def compute_allocations(
    snapshot: Snapshot, worker_pct: int
) -> tuple[list[dict[str, Any]], dict[str, int], int]:
    """Return (allocation rows, aggregates, exposure) for a snapshot.

    Rounding (OD-1): ``policy.split`` rounds the worker share HALF_UP first
    and the employer takes the remainder, once at unit level; per-tranche
    slices then fill sequentially so unit totals always conserve.
    """
    worker_share_total, employer_share_total = split(snapshot.eligible_total, worker_pct)
    aggregates = {
        "eligible": snapshot.eligible_total,
        "protected": snapshot.floor_remaining,
        "worker_new": snapshot.floor_remaining + worker_share_total,
        "employer": employer_share_total,
        "outstanding": 0,
    }
    rows: list[dict[str, Any]] = []
    if snapshot.basis == "RECORD_ONLY":
        # Award is entitlement, not receipt: the worker-new portion stays an
        # outstanding external obligation until the confirmation path settles it.
        # With a cancellation supplement present, allocation rows are emitted
        # per record and filled sequentially (primary first): the protected
        # floor drains first, then the worker share, so unit totals conserve
        # exactly and each record keeps its own identity.
        aggregates["outstanding"] = aggregates["worker_new"]
        if snapshot.records:
            remaining_floor = snapshot.floor_remaining
            remaining_share = worker_share_total
            for rec in snapshot.records:
                balance_i = int(rec.balance_paise)
                protected_i = min(balance_i, remaining_floor)
                remaining_floor -= protected_i
                eligible_i = balance_i - protected_i
                share_i = min(eligible_i, remaining_share)
                remaining_share -= share_i
                employer_i = eligible_i - share_i
                rows.append(
                    {
                        "basis": "RECORD_ONLY",
                        "tranche_id": None,
                        "external_record_id": rec.id,
                        "gross_entitlement_paise": int(rec.agreed_due_paise),
                        "captured_paise": int(rec.agreed_due_paise),
                        "confirmed_worker_paise": int(rec.confirmed_total_paise),
                        "committed_worker_paise": 0,
                        "confirmed_employer_paise": 0,
                        "committed_employer_paise": 0,
                        "available_paise": balance_i,
                        "protected_paise": protected_i,
                        "eligible_paise": eligible_i,
                        "worker_new_paise": protected_i + share_i,
                        "employer_refund_paise": employer_i,
                        "outstanding_paise": protected_i + share_i,
                    }
                )
        else:
            rows.append(
                {
                    "basis": "RECORD_ONLY",
                    "tranche_id": None,
                    "external_record_id": snapshot.record.id if snapshot.record else None,
                    "gross_entitlement_paise": snapshot.gross,
                    "captured_paise": snapshot.gross,
                    "confirmed_worker_paise": snapshot.worker_secured,
                    "committed_worker_paise": 0,
                    "confirmed_employer_paise": 0,
                    "committed_employer_paise": 0,
                    "available_paise": snapshot.available_total,
                    "protected_paise": snapshot.floor_remaining,
                    "eligible_paise": snapshot.eligible_total,
                    "worker_new_paise": aggregates["worker_new"],
                    "employer_refund_paise": employer_share_total,
                    "outstanding_paise": aggregates["outstanding"],
                }
            )
        exposure = snapshot.available_total
        return rows, aggregates, exposure

    shortfall = max(0, snapshot.floor - snapshot.worker_secured - aggregates["worker_new"])
    aggregates["outstanding"] = shortfall
    floor_left = snapshot.floor_remaining
    worker_left = worker_share_total
    employer_left = employer_share_total
    for index, basis in enumerate(snapshot.tranches):
        avail = basis.available
        protected = min(floor_left, avail)
        floor_left -= protected
        rest = avail - protected
        worker_share = min(worker_left, rest)
        worker_left -= worker_share
        rest -= worker_share
        employer_share = min(employer_left, rest)
        employer_left -= employer_share
        rows.append(
            {
                "basis": "ESCROW",
                "tranche_id": basis.tranche.id,
                "external_record_id": None,
                "gross_entitlement_paise": snapshot.gross if index == 0 else 0,
                "captured_paise": basis.captured,
                "confirmed_worker_paise": basis.confirmed_worker,
                "committed_worker_paise": basis.committed_worker,
                "confirmed_employer_paise": basis.confirmed_employer,
                "committed_employer_paise": basis.committed_employer,
                "available_paise": avail,
                "protected_paise": protected,
                "eligible_paise": worker_share + employer_share,
                "worker_new_paise": protected + worker_share,
                "employer_refund_paise": employer_share,
                "outstanding_paise": shortfall if index == 0 else 0,
            }
        )
    exposure = snapshot.floor_remaining + snapshot.eligible_total + shortfall
    return rows, aggregates, exposure


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _allocation_view(row: DisputeAllocation) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "basis": row.basis,
        "tranche_id": str(row.tranche_id) if row.tranche_id else None,
        "external_record_id": str(row.external_record_id) if row.external_record_id else None,
        "gross_entitlement_paise": row.gross_entitlement_paise,
        "captured_paise": row.captured_paise,
        "confirmed_worker_paise": row.confirmed_worker_paise,
        "committed_worker_paise": row.committed_worker_paise,
        "confirmed_employer_paise": row.confirmed_employer_paise,
        "committed_employer_paise": row.committed_employer_paise,
        "available_paise": row.available_paise,
        "protected_paise": row.protected_paise,
        "eligible_paise": row.eligible_paise,
        "worker_new_paise": row.worker_new_paise,
        "employer_refund_paise": row.employer_refund_paise,
        "outstanding_paise": row.outstanding_paise,
    }


def dispute_view(
    dispute: Dispute, allocations: list[DisputeAllocation] | None = None
) -> dict[str, Any]:
    return {
        "id": str(dispute.id),
        "kind": dispute.kind,
        "scope_type": dispute.scope_type,
        "job_id": str(dispute.job_id) if dispute.job_id else None,
        "assignment_id": str(dispute.assignment_id) if dispute.assignment_id else None,
        "work_day_id": str(dispute.work_day_id) if dispute.work_day_id else None,
        "session_id": str(dispute.session_id) if dispute.session_id else None,
        "raised_by": str(dispute.raised_by),
        "raised_by_role": dispute.raised_by_role,
        "against_user_id": str(dispute.against_user_id),
        "category": dispute.category,
        "description": dispute.description,
        "status": dispute.status,
        "response_due_at": dispute.response_due_at.isoformat() if dispute.response_due_at else None,
        "responded_at": dispute.responded_at.isoformat() if dispute.responded_at else None,
        "sla_due_at": dispute.sla_due_at.isoformat() if dispute.sla_due_at else None,
        "overdue_flagged_at": (
            dispute.overdue_flagged_at.isoformat() if dispute.overdue_flagged_at else None
        ),
        "assigned_admin_id": (
            str(dispute.assigned_admin_id) if dispute.assigned_admin_id else None
        ),
        "decision": dispute.decision,
        "split_worker_pct": dispute.split_worker_pct,
        "neutral_worker_pct": dispute.neutral_worker_pct,
        "fault_finding": dispute.fault_finding,
        "fault_attributed_to_user_id": (
            str(dispute.fault_attributed_to_user_id)
            if dispute.fault_attributed_to_user_id
            else None
        ),
        "frivolous_flag": dispute.frivolous_flag,
        "decision_note": dispute.decision_note,
        "evidence_assessment": dispute.evidence_assessment,
        "decided_by": str(dispute.decided_by) if dispute.decided_by else None,
        "decided_at": dispute.decided_at.isoformat() if dispute.decided_at else None,
        "eligible_adjudicable_paise": dispute.eligible_adjudicable_paise,
        "worker_allocation_paise": dispute.worker_allocation_paise,
        "employer_allocation_paise": dispute.employer_allocation_paise,
        "outstanding_paise": dispute.outstanding_paise,
        "settlement_status": dispute.settlement_status,
        "created_at": dispute.created_at.isoformat() if dispute.created_at else None,
        "updated_at": dispute.updated_at.isoformat() if dispute.updated_at else None,
        "allocations": [_allocation_view(r) for r in (allocations or [])],
    }


async def _allocations_for(
    session: TransactionSession, dispute_id: uuid.UUID
) -> list[DisputeAllocation]:
    rows = (
        (
            await session.execute(
                select(DisputeAllocation)
                .where(DisputeAllocation.dispute_id == dispute_id)
                .order_by(DisputeAllocation.created_at, DisputeAllocation.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Raise
# ---------------------------------------------------------------------------


async def _open_dispute_exists(
    session: TransactionSession,
    unit_type: str,
    unit_id: uuid.UUID,
    kind: str,
    *,
    exclude_dispute_id: uuid.UUID | None = None,
) -> bool:
    stmt = select(Dispute.id).where(
        Dispute.kind == kind,
        Dispute.status.in_(OPEN_STATUSES),
        Dispute.work_day_id == unit_id
        if unit_type == "work_day"
        else Dispute.session_id == unit_id,
    )
    if exclude_dispute_id is not None:
        stmt = stmt.where(Dispute.id != exclude_dispute_id)
    return await session.scalar(stmt) is not None


async def _raise_eligibility(
    session: TransactionSession,
    *,
    assignment: BookingAssignment,
    unit: Any,
    unit_type: str,
    kind: str,
    category: str,
    now: dt.datetime,
    settings: Any,
) -> Snapshot:
    if await _open_dispute_exists(session, unit_type, unit.id, kind):
        raise Conflict(details={"reason": "dispute_already_open"})
    snapshot = await compute_snapshot(session, assignment, unit, unit_type, settings)
    window_seconds = await _setting_int(settings, "DISPUTE_RAISE_WINDOW_SECONDS", 72 * 3600)
    if kind == "FINANCIAL":
        if unit.status == "PAID" or unit.payment_state == "SETTLED":
            # Fully settled: complaint territory. The one exception is a
            # RECORD_ONLY unit carrying an outstanding cancellation-guarantee
            # supplement (a settled session on a multi-session assignment):
            # that supplement is uncommitted value and stays financial.
            has_supplement_outstanding = snapshot.basis == "RECORD_ONLY" and any(
                r.kind == "cancellation_supplement" and r.balance_paise > 0
                for r in snapshot.records
            )
            if not has_supplement_outstanding:
                raise Conflict(details={"reason": "unit_settled_use_complaint"})
        if snapshot.basis == "ESCROW":
            if snapshot.captured_total > 0 and snapshot.available_total == 0:
                raise Conflict(details={"reason": "financial_fully_committed_use_complaint"})
        else:
            record = snapshot.record
            contested = unit.payment_state == "CONTESTED" or any(
                r.state == "CONTESTED" for r in snapshot.records
            )
            if category in {"non_payment", "wrong_amount"} and not contested:
                anchor = record.created_at if record else None
                if anchor is None:
                    raise Conflict(details={"reason": "record_obligation_not_established"})
                if now < anchor + dt.timedelta(seconds=window_seconds):
                    raise Conflict(details={"reason": "dispute_too_early_record_only"})
            if snapshot.records and snapshot.available_total == 0 and category == "non_payment":
                raise Conflict(details={"reason": "nothing_outstanding"})
        return snapshot
    # COMPLAINT (correction A)
    fully_settled = unit.payment_state == "SETTLED" or unit.status == "PAID"
    if fully_settled:
        anchor = unit.payment_settled_at
        if anchor is None or now >= anchor + dt.timedelta(seconds=window_seconds):
            raise Conflict(details={"reason": "complaint_window_closed"})
        return snapshot
    if snapshot.basis == "ESCROW":
        tranche_ids = [t.tranche.id for t in snapshot.tranches]
        committed = False
        if tranche_ids:
            committed = (
                await session.scalar(
                    select(PaymentOperation.id).where(
                        PaymentOperation.tranche_id.in_(tranche_ids),
                        PaymentOperation.status.in_(_COMMITTED_OP_STATUSES),
                    )
                )
                is not None
            )
        if not committed:
            raise Conflict(details={"reason": "no_committed_operation_use_financial"})
    else:
        if snapshot.record is None or snapshot.worker_secured <= 0:
            raise Conflict(details={"reason": "no_settled_receipt_use_financial"})
    return snapshot


async def _set_unit_disputed(
    session: TransactionSession,
    unit: Any,
    unit_type: str,
    *,
    dispute_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_role: str,
    floor_paise: int,
    now: dt.datetime,
) -> str | None:
    """Move a unit to DISPUTED for a FINANCIAL dispute; returns prior state."""
    before: str | None = unit.status
    if unit_type == "work_day":
        if before in {"PAID", "CANCELLED"}:
            return None
        unit.status = "DISPUTED"
        unit.updated_at = now
        session.raw.add(
            WorkDayEvent(
                work_day_id=unit.id,
                assignment_id=unit.assignment_id,
                event_key=f"dispute:raised:{dispute_id}",
                before_status=before,
                after_status="DISPUTED",
                actor_type=actor_role,
                actor_id=actor_id,
                reason="dispute_raised_financial",
                created_at=now,
            )
        )
        return before
    from app.modules.work.hourly import can_transition
    from app.modules.work.hourly_lifecycle import _append_event, _provenance, _transition

    if before is None or not can_transition(before, "DISPUTED"):
        return None
    _transition(unit, "DISPUTED")
    unit.updated_at = now
    await _append_event(
        session,
        hourly=unit,
        event_key=f"hourly:{unit.id}:dispute_raised:{dispute_id}",
        before_status=before,
        after_status="DISPUTED",
        actor_type=actor_role,
        actor_id=actor_id,
        reason="dispute_raised_financial",
        now=now,
        evidence=_provenance(
            session_id=str(unit.id),
            reason_code="dispute_raised_financial",
            earned_floor_paise=floor_paise,
        ),
    )
    return before


async def _restore_unit(
    session: TransactionSession,
    unit: Any,
    unit_type: str,
    *,
    pre_state: str | None,
    dispute_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> bool:
    """Restore the pre-dispute unit status after resolution (F recovery)."""
    if pre_state is None or unit.status != "DISPUTED" or pre_state == "DISPUTED":
        return False
    before: str | None = unit.status
    if unit_type == "work_day":
        unit.status = pre_state
        unit.updated_at = now
        session.raw.add(
            WorkDayEvent(
                work_day_id=unit.id,
                assignment_id=unit.assignment_id,
                event_key=f"dispute:resolved:{dispute_id}",
                before_status=before,
                after_status=pre_state,
                actor_type="admin",
                actor_id=actor_id,
                reason="dispute_resolved",
                created_at=now,
            )
        )
        return True
    from app.modules.work.hourly import can_transition
    from app.modules.work.hourly_lifecycle import _append_event, _provenance, _transition

    if before is None or not can_transition(before, pre_state):
        return False
    _transition(unit, pre_state)
    unit.updated_at = now
    await _append_event(
        session,
        hourly=unit,
        event_key=f"hourly:{unit.id}:dispute_resolved:{dispute_id}",
        before_status=before,
        after_status=pre_state,
        actor_type="admin",
        actor_id=actor_id,
        reason="dispute_resolved",
        now=now,
        evidence=_provenance(
            session_id=str(unit.id),
            reason_code="dispute_resolved",
        ),
    )
    return True


async def _rearm_timer(
    session: TransactionSession,
    *,
    action_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    run_at: dt.datetime,
) -> None:
    """Re-arm a timer with its original anchor (F): never extends deadlines,
    never duplicates a still-pending generation."""
    latest = await session.scalar(
        select(ScheduledAction)
        .where(
            ScheduledAction.action_type == action_type,
            ScheduledAction.entity_id == entity_id,
        )
        .order_by(ScheduledAction.generation.desc(), ScheduledAction.id)
        .limit(1)
    )
    if latest is not None and latest.status == "pending":
        return
    generation = int(latest.generation) + 1 if latest is not None else 1
    await scheduler.schedule(
        session,
        action_type=action_type,
        entity_type=entity_type,
        entity_id=entity_id,
        run_at=run_at,
        generation=generation,
    )


async def raise_dispute(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    unit_type: str,
    unit_id: uuid.UUID,
    kind: str,
    category: str,
    description: str,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    _job, assignment, unit = await _lock_chain(session, unit_type, unit_id)
    if actor_id not in {assignment.worker_id, assignment.employer_id}:
        raise NotFound()
    if assignment.status not in {"booked", "in_progress", "completed", "cancelled"}:
        raise Conflict(details={"reason": "booking_not_active"})
    snapshot = await _raise_eligibility(
        session,
        assignment=assignment,
        unit=unit,
        unit_type=unit_type,
        kind=kind,
        category=category,
        now=now,
        settings=settings,
    )
    raised_by_role = "worker" if actor_id == assignment.worker_id else "employer"
    against_user_id = assignment.employer_id if raised_by_role == "worker" else assignment.worker_id
    response_seconds = await _setting_int(settings, "DISPUTE_RESPONSE_SECONDS", 86400)
    sla_seconds = await _setting_int(settings, "DISPUTE_SLA_SECONDS", 259200)
    response_due = now + dt.timedelta(seconds=response_seconds)
    sla_due = now + dt.timedelta(seconds=sla_seconds)
    dispute = Dispute(
        kind=kind,
        scope_type="work_day" if unit_type == "work_day" else "hourly_session",
        job_id=None,
        assignment_id=assignment.id,
        work_day_id=unit.id if unit_type == "work_day" else None,
        session_id=unit.id if unit_type == "session" else None,
        raised_by=actor_id,
        raised_by_role=raised_by_role,
        against_user_id=against_user_id,
        category=category,
        description=description.strip(),
        status="OPEN",
        response_due_at=response_due,
        sla_due_at=sla_due,
        settlement_status="NOT_APPLICABLE",
        created_at=now,
        updated_at=now,
    )
    session.raw.add(dispute)
    await session.flush()

    if kind == "FINANCIAL":
        from app.modules.payments.funding import cancel_action
        from app.modules.payments.settlement import freeze_tranche

        for basis in snapshot.tranches:
            if basis.available > 0:
                await freeze_tranche(
                    session,
                    tranche_id=basis.tranche.id,
                    dispute_id=dispute.id,
                    actor=actor_id,
                    now=now,
                )
        await cancel_action(session, "AUTO_APPROVE", unit.id, now)
        pre_state = await _set_unit_disputed(
            session,
            unit,
            unit_type,
            dispute_id=dispute.id,
            actor_id=actor_id,
            actor_role=raised_by_role,
            floor_paise=snapshot.floor,
            now=now,
        )
        dispute.pre_dispute_state = pre_state if pre_state is not None else unit.status
    await scheduler.schedule(
        session,
        action_type="DISPUTE_RESPONSE_DUE",
        entity_type="dispute",
        entity_id=dispute.id,
        run_at=response_due,
    )
    await scheduler.schedule(
        session,
        action_type="DISPUTE_SLA_24H",
        entity_type="dispute",
        entity_id=dispute.id,
        run_at=now + dt.timedelta(hours=24),
    )
    await scheduler.schedule(
        session,
        action_type="DISPUTE_SLA_48H",
        entity_type="dispute",
        entity_id=dispute.id,
        run_at=now + dt.timedelta(hours=48),
    )
    await scheduler.schedule(
        session,
        action_type="DISPUTE_SLA_72H",
        entity_type="dispute",
        entity_id=dispute.id,
        run_at=sla_due,
    )
    await _notify(session, "dispute.raised", dispute.id, against_user_id, now=now)
    await alert_admins(session, dispute=dispute, kind="new_dispute", now=now)
    _audit(
        session,
        "dispute.raised",
        dispute.id,
        actor_id=actor_id,
        after={"kind": kind, "category": category, "unit_type": unit_type},
    )
    await session.flush()
    await session.raw.refresh(dispute)
    return dispute_view(dispute)


# ---------------------------------------------------------------------------
# Party reads / messages / evidence
# ---------------------------------------------------------------------------


def _party_role(dispute: Dispute, user_id: uuid.UUID) -> str | None:
    if dispute.raised_by == user_id:
        return dispute.raised_by_role
    if dispute.against_user_id == user_id:
        return "employer" if dispute.raised_by_role == "worker" else "worker"
    return None


async def list_mine(session: TransactionSession, user_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = list(
        (
            await session.execute(
                select(Dispute)
                .where((Dispute.raised_by == user_id) | (Dispute.against_user_id == user_id))
                .order_by(Dispute.created_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    return [dispute_view(r) for r in rows]


async def get_for_party(
    session: TransactionSession, dispute_id: uuid.UUID, *, user_id: uuid.UUID
) -> dict[str, Any]:
    dispute = await _lock_dispute(session, dispute_id)
    if _party_role(dispute, user_id) is None:
        raise NotFound()
    result = dispute_view(dispute, await _allocations_for(session, dispute.id))
    result["messages"] = await _messages(session, dispute.id)
    result["evidence"] = await _evidence_entries(session, dispute.id)
    return result


async def _messages(session: TransactionSession, dispute_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = list(
        (
            await session.execute(
                select(DisputeMessage)
                .where(DisputeMessage.dispute_id == dispute_id)
                .order_by(DisputeMessage.created_at, DisputeMessage.id)
                .limit(500)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": str(r.id),
            "author_type": r.author_type,
            "author_id": str(r.author_id),
            "body": r.body,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def _evidence_entries(
    session: TransactionSession, dispute_id: uuid.UUID
) -> list[dict[str, Any]]:
    rows = list(
        (
            await session.execute(
                select(DisputeEvidence)
                .where(DisputeEvidence.dispute_id == dispute_id)
                .order_by(DisputeEvidence.created_at, DisputeEvidence.id)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": str(r.id),
            "file_id": str(r.file_id),
            "submitted_by": str(r.submitted_by),
            "note": r.note,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def add_message(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    *,
    author_id: uuid.UUID,
    author_type: str,  # worker | employer | admin
    body: str,
    now: dt.datetime,
) -> dict[str, Any]:
    dispute = await _lock_dispute(session, dispute_id)
    if dispute.status in {"RESOLVED", "CLOSED"}:
        raise Conflict(details={"reason": "dispute_closed"})
    if author_type != "admin" and _party_role(dispute, author_id) is None:
        raise NotFound()
    message = DisputeMessage(
        dispute_id=dispute.id,
        author_type=author_type,
        author_id=author_id,
        body=body.strip(),
        created_at=now,
    )
    session.raw.add(message)
    await session.flush()
    # OD-12: only the first valid *counterparty* party response counts.
    if author_type != "admin" and author_id != dispute.raised_by and dispute.responded_at is None:
        dispute.responded_at = now
    recipients: list[uuid.UUID]
    if author_type == "admin":
        recipients = [dispute.raised_by, dispute.against_user_id]
    else:
        recipients = [
            dispute.against_user_id if author_id == dispute.raised_by else dispute.raised_by
        ]
    for recipient in recipients:
        await _notify(
            session,
            "dispute.message",
            dispute.id,
            recipient,
            now=now,
            key_suffix=f"msg:{message.id}",
        )
    _audit(
        session,
        "dispute.message_added",
        dispute.id,
        actor_id=author_id,
        actor_type="admin" if author_type == "admin" else "user",
        after={"author_type": author_type},
    )
    return {
        "id": str(message.id),
        "author_type": message.author_type,
        "author_id": str(message.author_id),
        "body": message.body,
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }


def _scan_acceptable(file_row: File, *, production: bool) -> bool:
    if file_row.deleted_at is not None or file_row.scan_sha256 != file_row.sha256:
        return False
    if file_row.scanned_status == "clean":
        return True
    # Dev/test scanners are absent by design (status "skipped"); production
    # fail-closed means a skipped scan is never acceptable there (OD-10).
    return file_row.scanned_status == "skipped" and not production


async def attach_evidence(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    file_id: uuid.UUID,
    note: str | None,
    now: dt.datetime,
    production: bool,
) -> dict[str, Any]:
    dispute = await _lock_dispute(session, dispute_id)
    if _party_role(dispute, actor_id) is None:
        raise NotFound()
    if dispute.status in {"RESOLVED", "CLOSED"}:
        raise Conflict(details={"reason": "dispute_closed"})
    file_row = await session.scalar(select(File).where(File.id == file_id).with_for_update())
    if (
        file_row is None
        or file_row.owner_user_id != actor_id
        or file_row.purpose != "dispute_evidence"
        or file_row.content_type not in _IMAGE_TYPES
        or not _scan_acceptable(file_row, production=production)
    ):
        raise ValidationFailed(details={"reason": "evidence_file_invalid"})
    # The dispute row lock serializes attachers, making the cumulative
    # five-per-party cap atomic under concurrency (OD-7).
    count = int(
        await session.scalar(
            select(func.count())
            .select_from(DisputeEvidence)
            .where(
                DisputeEvidence.dispute_id == dispute.id,
                DisputeEvidence.submitted_by == actor_id,
            )
        )
        or 0
    )
    if count >= MAX_EVIDENCE_PER_PARTY:
        raise Conflict(details={"reason": "evidence_limit_reached"})
    duplicate = await session.scalar(
        select(DisputeEvidence.id).where(
            DisputeEvidence.dispute_id == dispute.id,
            DisputeEvidence.file_id == file_id,
        )
    )
    if duplicate is not None:
        raise Conflict(details={"reason": "evidence_duplicate"})
    evidence = DisputeEvidence(
        dispute_id=dispute.id,
        file_id=file_id,
        submitted_by=actor_id,
        note=note.strip() if note else None,
        created_at=now,
    )
    session.raw.add(evidence)
    await session.flush()
    if actor_id != dispute.raised_by and dispute.responded_at is None:
        dispute.responded_at = now
    other = dispute.against_user_id if actor_id == dispute.raised_by else dispute.raised_by
    await _notify(
        session,
        "dispute.message",
        dispute.id,
        other,
        now=now,
        key_suffix=f"evidence:{evidence.id}",
    )
    _audit(
        session,
        "dispute.evidence_added",
        dispute.id,
        actor_id=actor_id,
        after={"evidence_id": str(evidence.id)},
    )
    return {
        "id": str(evidence.id),
        "file_id": str(evidence.file_id),
        "submitted_by": str(evidence.submitted_by),
        "note": evidence.note,
        "created_at": evidence.created_at.isoformat() if evidence.created_at else None,
    }


async def resolve_evidence_download(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    evidence_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    admin_role: str | None,
    production: bool,
    storage_backend: str,
) -> dict[str, Any]:
    # All DB checks for an evidence download, without touching storage.
    # HTTP routers call this inside a transaction, close it, sign the URL
    # outside any transaction (correction C), then record the admin audit
    # in a second short transaction via audit_evidence_access.
    dispute = await _lock_dispute(session, dispute_id)
    evidence = await session.scalar(
        select(DisputeEvidence).where(
            DisputeEvidence.id == evidence_id,
            DisputeEvidence.dispute_id == dispute.id,
        )
    )
    if evidence is None:
        raise NotFound()
    if admin_role is not None:
        if admin_role not in {"moderator", "super_admin"}:
            raise Forbidden(details={"reason": "evidence_access_denied"})
    elif _party_role(dispute, actor_id) is None:
        raise NotFound()
    file_row = await session.scalar(select(File).where(File.id == evidence.file_id))
    if file_row is None or not _scan_acceptable(file_row, production=production):
        raise NotFound()
    if storage_backend == "s3" and not file_row.storage_version_id:
        from app.core.errors import ServiceUnavailable

        raise ServiceUnavailable(details={"reason": "s3_versioning_required"})
    return {
        "dispute_id": dispute.id,
        "evidence_id": evidence.id,
        "file_id": evidence.file_id,
        "storage_key": file_row.storage_key,
        "storage_version_id": file_row.storage_version_id,
        "actor_id": actor_id,
        "admin_role": admin_role,
    }


def audit_evidence_access(
    session: TransactionSession, target: dict[str, Any], *, now: dt.datetime
) -> None:
    if target["admin_role"] is None:
        return
    admin_audit(
        session,
        actor=target["actor_id"],
        action="dispute.evidence_accessed",
        entity="dispute",
        target=target["dispute_id"],
        now=now,
        after={"evidence_id": str(target["evidence_id"]), "file_id": str(target["file_id"])},
    )


async def ensure_evidence_display_key(
    sessionmaker: Any, target: dict[str, Any], *, storage: Any
) -> str:
    """Return the storage key of the sanitized evidence derivative (OD-7).

    The original upload is never served cross-party: EXIF/XMP/IPTC metadata
    (GPS, device, timestamps) is stripped by bounded re-encoding before any
    signed URL is issued. Derivation runs outside any transaction (storage
    reads/writes forbid them), is idempotent via ``File.sanitized_storage_key``,
    and fails closed — any read, decode or verification failure raises
    ``ServiceUnavailable`` rather than falling back to the original bytes.
    """
    file_id: uuid.UUID = target["file_id"]
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(select(File).where(File.id == file_id))
        if row is None:
            raise NotFound()
        if row.sanitized_storage_key:
            return str(row.sanitized_storage_key)
        original_key = str(row.storage_key)
    try:
        raw = await storage.read(original_key, MAX_INPUT_BYTES)
    except Exception as exc:
        raise ServiceUnavailable(details={"reason": "evidence_sanitization_failed"}) from exc
    try:
        clean, _content_type = await asyncio.to_thread(sanitize_evidence_image, raw)
    except Exception as exc:  # ImageRejected or any decoder failure: fail closed.
        raise ServiceUnavailable(details={"reason": "evidence_sanitization_failed"}) from exc
    # Deterministic per-file derivative identity (64-hex final/ key, the
    # only shape both storage backends' immutable writers accept).
    key = "final/" + sha256_hex(str(file_id))
    # A concurrent derivation may win the immutable write; bytes match.
    with contextlib.suppress(FileExistsError):
        await storage.put_final(key, clean)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(select(File).where(File.id == file_id))
        if row is not None and not row.sanitized_storage_key:
            row.sanitized_storage_key = key
            await uow.session.flush()
    return key


async def evidence_url(
    sessionmaker: Any,
    dispute_id: uuid.UUID,
    evidence_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    admin_role: str | None,
    now: dt.datetime,
    storage: Any,
    production: bool,
    storage_backend: str,
) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        target = await resolve_evidence_download(
            uow.session,
            dispute_id,
            evidence_id,
            actor_id=actor_id,
            admin_role=admin_role,
            production=production,
            storage_backend=storage_backend,
        )
    key = await ensure_evidence_display_key(sessionmaker, target, storage=storage)
    until = int(now.timestamp()) + 60
    url = await storage.download_url(target["file_id"], key, until, None)
    async with UnitOfWork(sessionmaker) as uow:
        audit_evidence_access(uow.session, target, now=now)
    return {"download_url": url, "expires_at": str(until)}


# ---------------------------------------------------------------------------
# Admin reads / assign
# ---------------------------------------------------------------------------


def _masked_view(dispute: Dispute) -> dict[str, Any]:
    """Support-role projection (OD-9): operational presence only — no amounts,
    no evidence, no decision payloads."""
    view = dispute_view(dispute)
    for key in (
        "eligible_adjudicable_paise",
        "worker_allocation_paise",
        "employer_allocation_paise",
        "outstanding_paise",
        "decision_note",
        "evidence_assessment",
        "fault_attributed_to_user_id",
        "split_worker_pct",
        "neutral_worker_pct",
    ):
        view[key] = None
    view["allocations"] = []
    return view


async def admin_queue(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    actor_role: str,
    status: str | None = None,
    assigned: str | None = None,
) -> list[dict[str, Any]]:
    stmt = select(Dispute).order_by(Dispute.sla_due_at, Dispute.created_at)
    if status:
        stmt = stmt.where(Dispute.status == status)
    if assigned == "me":
        stmt = stmt.where(Dispute.assigned_admin_id == actor_id)
    elif assigned == "unassigned":
        stmt = stmt.where(Dispute.assigned_admin_id.is_(None))
    rows = list((await session.execute(stmt.limit(100))).scalars().all())
    if actor_role == "support":
        return [_masked_view(r) for r in rows]
    return [dispute_view(r) for r in rows]


async def admin_alerts_list(
    session: TransactionSession, *, actor_id: uuid.UUID
) -> list[dict[str, Any]]:
    rows = list(
        (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "dispute.admin_alert",
                    AuditLog.after["admin_id"].astext == str(actor_id),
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
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


async def admin_detail(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    *,
    actor_role: str,
) -> dict[str, Any]:
    dispute = await _lock_dispute(session, dispute_id)
    if actor_role == "support":
        result = _masked_view(dispute)
        evidence_rows = await _evidence_entries(session, dispute.id)
        result["evidence_count"] = len(evidence_rows)
        result["messages"] = await _messages(session, dispute.id)
        return result
    result = dispute_view(dispute, await _allocations_for(session, dispute.id))
    result["messages"] = await _messages(session, dispute.id)
    result["evidence"] = await _evidence_entries(session, dispute.id)
    # Timeline: work events + a compact payment-operation summary.
    if dispute.scope_type == "work_day" and dispute.work_day_id:
        events = list(
            (
                await session.execute(
                    select(WorkDayEvent)
                    .where(WorkDayEvent.work_day_id == dispute.work_day_id)
                    .order_by(WorkDayEvent.created_at)
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )
        result["work_events"] = [
            {
                "event_key": e.event_key,
                "before_status": e.before_status,
                "after_status": e.after_status,
                "actor_type": e.actor_type,
                "reason": e.reason,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in events
        ]
        tranche_ids_stmt = select(EscrowTranche.id).where(
            EscrowTranche.work_day_id == dispute.work_day_id
        )
    elif dispute.scope_type == "hourly_session" and dispute.session_id:
        events = list(
            (
                await session.execute(
                    select(HourlySessionEvent)
                    .where(HourlySessionEvent.session_id == dispute.session_id)
                    .order_by(HourlySessionEvent.created_at)
                    .limit(200)
                )
            )
            .scalars()
            .all()
        )
        result["work_events"] = [
            {
                "event_key": e.event_key,
                "before_status": e.before_status,
                "after_status": e.after_status,
                "actor_type": e.actor_type,
                "reason": e.reason,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in events
        ]
        tranche_ids_stmt = select(EscrowTranche.id).where(
            EscrowTranche.session_id == dispute.session_id
        )
    else:
        result["work_events"] = []
        tranche_ids_stmt = None
    if tranche_ids_stmt is not None:
        tranche_ids = list((await session.execute(tranche_ids_stmt)).scalars().all())
        ops = []
        if tranche_ids:
            ops = list(
                (
                    await session.execute(
                        select(PaymentOperation)
                        .where(PaymentOperation.tranche_id.in_(tranche_ids))
                        .order_by(PaymentOperation.created_at)
                        .limit(200)
                    )
                )
                .scalars()
                .all()
            )
        result["payment_operations"] = [
            {
                "id": str(o.id),
                "kind": o.kind,
                "status": o.status,
                "requested_amount_paise": o.requested_amount_paise,
                "confirmed_amount_paise": o.confirmed_amount_paise,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in ops
        ]
    else:
        result["payment_operations"] = []
    return result


# ---------------------------------------------------------------------------
# Prompt 19 extension point (deliberately unimplemented): an AI dispute
# summary must be built ONLY from the facts assembled above (dispute,
# messages, evidence metadata, work events, payment operations, allocations)
# and must never write a decision. Nothing in Prompt 17 depends on it.
# ---------------------------------------------------------------------------


async def assign(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    *,
    admin_id: uuid.UUID | None,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> dict[str, Any]:
    dispute = await _lock_dispute(session, dispute_id)
    if dispute.status in {"RESOLVED", "CLOSED"}:
        raise Conflict(details={"reason": "dispute_closed"})
    target_id = admin_id or actor_id
    target = await session.scalar(select(AdminUser).where(AdminUser.id == target_id))
    if (
        target is None
        or target.status != "active"
        or target.role not in {"moderator", "super_admin"}
    ):
        raise Conflict(details={"reason": "invalid_assignee"})
    dispute.assigned_admin_id = target_id
    if dispute.status in {"OPEN", "AWAITING_RESPONSE"}:
        dispute.status = "UNDER_REVIEW"
    await alert_admins(session, dispute=dispute, kind="assigned", now=now, admin_ids=[target_id])
    admin_audit(
        session,
        actor=actor_id,
        action="dispute.assigned",
        entity="dispute",
        target=dispute.id,
        now=now,
        after={"assigned_admin_id": str(target_id)},
    )
    await session.flush()
    await session.raw.refresh(dispute)
    return dispute_view(dispute, await _allocations_for(session, dispute.id))


# ---------------------------------------------------------------------------
# Decision execution
# ---------------------------------------------------------------------------


def _intent_hash(body: Any, fault_finding: str) -> str:
    intent = {
        "decision": body.decision,
        "split_worker_pct": body.split_worker_pct,
        "neutral_worker_pct": body.neutral_worker_pct,
        "fault_attributed_to_user_id": (
            str(body.fault_attributed_to_user_id) if body.fault_attributed_to_user_id else None
        ),
        "fault_finding": fault_finding,
        "frivolous": bool(body.frivolous),
        "decision_note": body.decision_note.strip(),
        "evidence_assessment": body.evidence_assessment.strip(),
    }
    return sha256_hex(canonical_body(intent))


def _validate_decision(dispute: Dispute, snapshot: Snapshot, body: Any) -> tuple[str, str | None]:
    """Return (fault_finding, fault_user_id) or raise the coherence errors."""
    fault_user = body.fault_attributed_to_user_id
    if body.decision == "SPLIT" and body.split_worker_pct is None:
        raise ValidationFailed(details={"reason": "split_pct_required"})
    if body.decision != "SPLIT" and body.split_worker_pct is not None:
        raise ValidationFailed(details={"reason": "split_pct_only_for_split"})
    if body.decision == "NEUTRAL":
        if body.neutral_worker_pct is None and snapshot.eligible_total > 0:
            raise ValidationFailed(details={"reason": "neutral_pct_required"})
        if fault_user is not None:
            raise ValidationFailed(details={"reason": "neutral_cannot_attribute_fault"})
    elif body.neutral_worker_pct is not None:
        raise ValidationFailed(details={"reason": "neutral_pct_only_for_neutral"})
    parties = {dispute.raised_by, dispute.against_user_id}
    if fault_user is not None and fault_user not in parties:
        raise ValidationFailed(details={"reason": "fault_not_a_party"})
    if body.decision == "FAVOUR_WORKER" and fault_user is not None:
        employer_id = (
            dispute.against_user_id if dispute.raised_by_role == "worker" else dispute.raised_by
        )
        if fault_user != employer_id:
            raise ValidationFailed(details={"reason": "fault_must_be_employer_for_worker_favour"})
    if body.decision == "FAVOUR_EMPLOYER" and fault_user is not None:
        worker_id = (
            dispute.raised_by if dispute.raised_by_role == "worker" else dispute.against_user_id
        )
        if fault_user != worker_id:
            raise ValidationFailed(details={"reason": "fault_must_be_worker_for_employer_favour"})
    return ("fault" if fault_user is not None else "no_fault"), (
        str(fault_user) if fault_user else None
    )


async def _apply_honour(
    session: TransactionSession,
    *,
    dispute: Dispute,
    assignment: BookingAssignment,
    body: Any,
    maker_id: uuid.UUID,
    now: dt.datetime,
    settings: Any,
) -> None:
    """OD-2 Honour contract. Raising scores 0; wins/losses exist only under
    explicit fault on a FAVOUR_* decision; SPLIT/NEUTRAL never score a win or
    loss; frivolous never stacks with a stronger lost deduction."""
    from app.db.models.enums import HonourEventType
    from app.modules.honour.events import DisputeFrivolousEvidence, DisputeOutcomeEvidence
    from app.modules.honour.service import apply_event

    worker_id = assignment.worker_id
    employer_id = assignment.employer_id

    def _role(user_id: uuid.UUID) -> str:
        return "worker" if user_id == worker_id else "employer"

    fault_user = body.fault_attributed_to_user_id
    lost_applied_to: uuid.UUID | None = None
    if fault_user is not None and body.decision in {"FAVOUR_WORKER", "FAVOUR_EMPLOYER"}:
        winner_id = worker_id if body.decision == "FAVOUR_WORKER" else employer_id
        evidence = DisputeOutcomeEvidence(
            dispute_id=dispute.id, fault_attributed_to=fault_user
        ).model_dump(mode="json")
        await apply_event(
            session,
            user_id=fault_user,
            role=_role(fault_user),
            event_type=HonourEventType.DISPUTE_LOST,
            scope_type="dispute",
            scope_id=str(dispute.id),
            reason="Dispute decided against you with fault attributed to you.",
            actor_type="admin",
            actor_id=maker_id,
            now=now,
            settings=settings,
            evidence=evidence,
        )
        lost_applied_to = fault_user
        if not (body.frivolous and winner_id == dispute.raised_by):
            await apply_event(
                session,
                user_id=winner_id,
                role=_role(winner_id),
                event_type=HonourEventType.DISPUTE_WON,
                scope_type="dispute",
                scope_id=str(dispute.id),
                reason="Dispute decided in your favour with fault attributed to the other party.",
                actor_type="admin",
                actor_id=maker_id,
                now=now,
                settings=settings,
                evidence=evidence,
            )
    if body.frivolous and lost_applied_to != dispute.raised_by:
        # No stacking: when the raiser already carries the stronger lost
        # deduction (-5), the frivolous -3 is recorded in the decision/audit
        # but not applied as a second Honour event.
        evidence = DisputeFrivolousEvidence(
            dispute_id=dispute.id,
            frivolous_finding=True,
            finding_note=body.decision_note.strip()[:500],
        ).model_dump(mode="json")
        await apply_event(
            session,
            user_id=dispute.raised_by,
            role=_role(dispute.raised_by),
            event_type=HonourEventType.DISPUTE_FRIVOLOUS,
            scope_type="dispute",
            scope_id=str(dispute.id),
            reason="Dispute recorded as frivolous by an explicit adjudicated finding.",
            actor_type="admin",
            actor_id=maker_id,
            now=now,
            settings=settings,
            evidence=evidence,
        )


async def _execute_decision_core(
    session: TransactionSession,
    *,
    dispute: Dispute,
    assignment: BookingAssignment,
    unit: Any,
    unit_type: str,
    snapshot: Snapshot,
    rows: list[dict[str, Any]],
    aggregates: dict[str, int],
    body: Any,
    fault_finding: str,
    maker_id: uuid.UUID,
    intent_hash: str,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    from app.modules.payments.settlement import reserve, sync_work_payment

    is_complaint = dispute.kind == "COMPLAINT"
    operations_created = 0
    if is_complaint:
        dispute.eligible_adjudicable_paise = 0
        dispute.worker_allocation_paise = 0
        dispute.employer_allocation_paise = 0
        dispute.outstanding_paise = 0
        dispute.settlement_status = "NOT_APPLICABLE"
    else:
        dispute.eligible_adjudicable_paise = aggregates["eligible"]
        dispute.worker_allocation_paise = aggregates["worker_new"]
        dispute.employer_allocation_paise = aggregates["employer"]
        dispute.outstanding_paise = aggregates["outstanding"]
        for row in rows:
            allocation = DisputeAllocation(
                dispute_id=dispute.id,
                tranche_id=row["tranche_id"],
                external_record_id=row["external_record_id"],
                basis=row["basis"],
                gross_entitlement_paise=row["gross_entitlement_paise"],
                captured_paise=row["captured_paise"],
                confirmed_worker_paise=row["confirmed_worker_paise"],
                committed_worker_paise=row["committed_worker_paise"],
                confirmed_employer_paise=row["confirmed_employer_paise"],
                committed_employer_paise=row["committed_employer_paise"],
                available_paise=row["available_paise"],
                protected_paise=row["protected_paise"],
                eligible_paise=row["eligible_paise"],
                worker_new_paise=row["worker_new_paise"],
                employer_refund_paise=row["employer_refund_paise"],
                outstanding_paise=row["outstanding_paise"],
                created_at=now,
            )
            session.raw.add(allocation)
        if snapshot.basis == "ESCROW":
            for row in rows:
                for kind, amount, suffix in (
                    ("RELEASE", row["worker_new_paise"], "release"),
                    ("REFUND", row["employer_refund_paise"], "refund"),
                ):
                    if amount > 0:
                        created = await reserve(
                            session,
                            tranche_id=row["tranche_id"],
                            kind=kind,
                            amount_paise=amount,
                            occurrence=f"dispute:{dispute.id}:{suffix}",
                            actor_id=maker_id,
                            now=now,
                            dispute_authorized=True,
                        )
                        operations_created += len(created)
            if operations_created:
                dispute.settlement_status = "PENDING"
            elif aggregates["outstanding"] > 0:
                dispute.settlement_status = "OUTSTANDING"
            else:
                dispute.settlement_status = "SETTLED"
            for basis in snapshot.tranches:
                await sync_work_payment(session, basis.tranche, now=now, settings=settings)
        else:
            # RECORD_ONLY (correction B): record the adjudicated obligation;
            # money moves only through the worker-confirmation path. Waivers
            # apply per record (primary plus any cancellation supplement) so
            # every record keeps confirmed + balance + waived = agreed.
            employer_waived = aggregates["employer"]
            if not snapshot.records and snapshot.gross <= 0:
                dispute.settlement_status = "SETTLED"
            else:
                all_records: list[ExternalPaymentRecord] = []
                if not snapshot.records:
                    created_record = ExternalPaymentRecord(
                        assignment_id=assignment.id,
                        work_day_id=unit.id if unit_type == "work_day" else None,
                        session_id=unit.id if unit_type == "session" else None,
                        agreed_due_paise=snapshot.gross,
                        confirmed_total_paise=0,
                        balance_paise=snapshot.gross - employer_waived,
                        waived_paise=employer_waived,
                        state="OUTSTANDING",
                        version=1,
                        kind="primary",
                        occurrence_key=None,
                        created_at=now,
                    )
                    session.raw.add(created_record)
                    await session.flush()
                    all_records = [created_record]
                    for row in rows:
                        if row["external_record_id"] is None:
                            row["external_record_id"] = created_record.id
                            allocation = await session.scalar(
                                select(DisputeAllocation).where(
                                    DisputeAllocation.dispute_id == dispute.id,
                                    DisputeAllocation.basis == "RECORD_ONLY",
                                )
                            )
                            if allocation is not None:
                                allocation.external_record_id = created_record.id
                else:
                    all_records = list(snapshot.records)
                    by_id = {r.id: r for r in all_records}
                    for row in rows:
                        rec = by_id[row["external_record_id"]]
                        waived_i = int(row["employer_refund_paise"])
                        if waived_i:
                            # ``agreed_due_paise`` is a DB-immutable identity
                            # field (0005 guard): the waiver moves balance
                            # into ``waived_paise`` so the identity holds.
                            rec.balance_paise -= waived_i
                            rec.waived_paise += waived_i
                            rec.version += 1
                for rec in all_records:
                    if rec.balance_paise == 0:
                        if rec.waived_paise > 0:
                            rec.state = "WAIVED_BY_VALID_DECISION"
                        # else: fully confirmed before the dispute; keep SETTLED.
                    else:
                        rec.state = (
                            "PARTIALLY_PAID" if rec.confirmed_total_paise > 0 else "OUTSTANDING"
                        )
                total_balance = sum(int(r.balance_paise) for r in all_records)
                total_confirmed = sum(int(r.confirmed_total_paise) for r in all_records)
                if total_balance == 0:
                    unit.payment_state = "WAIVED_BY_VALID_DECISION"
                    if unit.payment_settled_at is None:
                        unit.payment_settled_at = now
                    dispute.settlement_status = "SETTLED"
                else:
                    unit.payment_state = "PARTIALLY_PAID" if total_confirmed > 0 else "OUTSTANDING"
                    dispute.settlement_status = "ADJUDICATED_OUTSTANDING"
                unit.updated_at = now

    dispute.decision = body.decision
    dispute.split_worker_pct = body.split_worker_pct if body.decision == "SPLIT" else None
    dispute.neutral_worker_pct = body.neutral_worker_pct if body.decision == "NEUTRAL" else None
    dispute.fault_finding = fault_finding
    dispute.fault_attributed_to_user_id = body.fault_attributed_to_user_id
    dispute.frivolous_flag = bool(body.frivolous)
    dispute.decision_note = body.decision_note.strip()
    dispute.evidence_assessment = body.evidence_assessment.strip()
    dispute.decided_by = maker_id
    dispute.decided_at = now
    dispute.decision_hash = intent_hash
    dispute.status = "RESOLVED"

    restored = False
    if not is_complaint:
        restored = await _restore_unit(
            session,
            unit,
            unit_type,
            pre_state=dispute.pre_dispute_state,
            dispute_id=dispute.id,
            actor_id=maker_id,
            now=now,
        )
        # F recovery: re-arm only the timers that still apply, anchored to
        # the ORIGINAL finish/clock-out instants (the dispute grants no new
        # approval window) and only when no other financial dispute remains
        # open on the unit.
        if (
            restored
            and unit.status in {"WORK_FINISHED", "CLOCKED_OUT"}
            and not await _open_dispute_exists(
                session,
                unit_type,
                unit.id,
                "FINANCIAL",
                exclude_dispute_id=dispute.id,
            )
        ):
            window = await _setting_int(settings, "APPROVAL_WINDOW_SECONDS", 86400)
            if unit_type == "work_day" and unit.work_finished_at is not None:
                anchor = unit.work_finished_at
                await _rearm_timer(
                    session,
                    action_type="APPROVAL_REMINDER_12H",
                    entity_type="work_unit",
                    entity_id=unit.id,
                    run_at=anchor + dt.timedelta(hours=12),
                )
                await _rearm_timer(
                    session,
                    action_type="APPROVAL_REMINDER_22H",
                    entity_type="work_unit",
                    entity_id=unit.id,
                    run_at=anchor + dt.timedelta(hours=22),
                )
                await _rearm_timer(
                    session,
                    action_type="AUTO_APPROVE",
                    entity_type="work_unit",
                    entity_id=unit.id,
                    run_at=anchor + dt.timedelta(seconds=window),
                )
            elif unit_type == "session" and unit.clock_out_at is not None:
                await _rearm_timer(
                    session,
                    action_type="AUTO_APPROVE",
                    entity_type="work_unit",
                    entity_id=unit.id,
                    run_at=unit.clock_out_at + dt.timedelta(seconds=window),
                )

    await _apply_honour(
        session,
        dispute=dispute,
        assignment=assignment,
        body=body,
        maker_id=maker_id,
        now=now,
        settings=settings,
    )
    for action_type in (
        "DISPUTE_RESPONSE_DUE",
        "DISPUTE_SLA_24H",
        "DISPUTE_SLA_48H",
        "DISPUTE_SLA_72H",
    ):
        try:
            await scheduler.cancel(
                session,
                action_type=action_type,
                entity_id=dispute.id,
                reason="dispute_resolved",
                now=now,
            )
        except scheduler.InvalidActionStateError:  # noqa: S112 - timer already terminal; nothing to log
            continue
    admin_audit(
        session,
        actor=maker_id,
        action="dispute.decided",
        entity="dispute",
        target=dispute.id,
        now=now,
        after={
            "decision": body.decision,
            "fault_finding": fault_finding,
            "fault_attributed_to_user_id": (
                str(body.fault_attributed_to_user_id) if body.fault_attributed_to_user_id else None
            ),
            "frivolous": bool(body.frivolous),
            "eligible_adjudicable_paise": dispute.eligible_adjudicable_paise,
            "worker_allocation_paise": dispute.worker_allocation_paise,
            "employer_allocation_paise": dispute.employer_allocation_paise,
            "outstanding_paise": dispute.outstanding_paise,
            "settlement_status": dispute.settlement_status,
            "operations_created": operations_created,
        },
    )
    for party_id in (dispute.raised_by, dispute.against_user_id):
        await _notify(session, "dispute.decided", dispute.id, party_id, now=now)
    if restored:
        from app.modules.work.lifecycle import maybe_complete_job

        job = await session.scalar(select(Job).where(Job.id == unit.job_id))
        if job is not None:
            await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    await session.flush()
    await session.raw.refresh(dispute)
    return dispute_view(dispute, await _allocations_for(session, dispute.id))


def _decision_payload(
    body: Any,
    fault_finding: str,
    rows: list[dict[str, Any]],
    aggregates: dict[str, int],
    exposure: int,
    evidence_count: int | None = None,
    evidence_ids: list[dict[str, str]] | None = None,
    message_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "decision": body.decision,
        "split_worker_pct": body.split_worker_pct,
        "neutral_worker_pct": body.neutral_worker_pct,
        "fault_attributed_to_user_id": (
            str(body.fault_attributed_to_user_id) if body.fault_attributed_to_user_id else None
        ),
        "fault_finding": fault_finding,
        "frivolous": bool(body.frivolous),
        "decision_note": body.decision_note.strip(),
        "evidence_assessment": body.evidence_assessment.strip(),
        "eligible_paise": aggregates["eligible"],
        "worker_new_paise": aggregates["worker_new"],
        "employer_paise": aggregates["employer"],
        "outstanding_paise": aggregates["outstanding"],
        "exposure_paise": exposure,
        # The checker approves these exact material facts: the evidence
        # inventory by stable identity (evidence row + immutable file
        # reference) and the party-message identity set. Append-only storage
        # makes both sets grow-only, so any post-proposal party evidence or
        # message makes execution stale (decision_facts_changed), exactly
        # like a financial-fact change. System events (audits, timers,
        # assignments) are not in either set and never invalidate approval.
        "evidence_count": evidence_count,
        "evidence_ids": evidence_ids,
        "message_ids": message_ids,
        "allocations": [
            {
                "external_record_id": (
                    str(r["external_record_id"]) if r.get("external_record_id") else None
                ),
                "tranche_id": str(r["tranche_id"]) if r["tranche_id"] else None,
                "worker_new_paise": r["worker_new_paise"],
                "employer_refund_paise": r["employer_refund_paise"],
                "outstanding_paise": r["outstanding_paise"],
                "protected_paise": r["protected_paise"],
                "eligible_paise": r["eligible_paise"],
            }
            for r in rows
        ],
    }


async def _material_facts(
    session: TransactionSession, dispute_id: uuid.UUID
) -> tuple[int, list[dict[str, str]], list[str]]:
    """(evidence count, evidence identities, party-message identities).

    Identities only — never raw content — so the approval payload/audit
    trail carries no sensitive evidence material. Both sets are append-only
    (runtime grants + immutability triggers), hence growth is the only
    possible change and any growth invalidates a stale proposal.
    """
    evidence_rows = list(
        (
            await session.execute(
                select(DisputeEvidence.id, DisputeEvidence.file_id).where(
                    DisputeEvidence.dispute_id == dispute_id
                )
            )
        ).all()
    )
    evidence_ids = sorted(
        ({"evidence_id": str(row.id), "file_id": str(row.file_id)} for row in evidence_rows),
        key=lambda item: item["evidence_id"],
    )
    message_rows = list(
        (
            await session.execute(
                select(DisputeMessage.id).where(DisputeMessage.dispute_id == dispute_id)
            )
        )
        .scalars()
        .all()
    )
    message_ids = sorted(str(row) for row in message_rows)
    return len(evidence_ids), evidence_ids, message_ids


def _coi_blocked(admin: AdminUser | None, dispute: Dispute) -> bool:
    """OD-9 conflict of interest: an admin who *is* a party or is linked to
    a party (``admin_users.linked_user_id``) never decides or checks."""
    if admin is None:
        return True
    parties = {dispute.raised_by, dispute.against_user_id}
    return admin.id in parties or (
        admin.linked_user_id is not None and admin.linked_user_id in parties
    )


async def _cumulative_exposure(
    session: TransactionSession, assignment_id: uuid.UUID, now: dt.datetime
) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(AdminActionApproval.amount_paise), 0)).where(
            AdminActionApproval.related_assignment_id == assignment_id,
            AdminActionApproval.operation_type == DECISION_OPERATION,
            AdminActionApproval.state.in_(("pending", "approved", "executed")),
            (AdminActionApproval.state != "pending") | (AdminActionApproval.expires_at > now),
        )
    )
    return int(total or 0)


async def decide(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    body: Any,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    await admin_repo.lock_admin_changes(session)
    maker = await approvals.current_approver(session, actor_id, DISPUTES)
    dispute = await _lock_dispute(session, dispute_id)
    if _coi_blocked(maker, dispute):
        raise Forbidden(details={"reason": "conflict_of_interest"})
    # Replay identity is the decision *intent* (OD-3): an identical replay
    # returns the stored outcome even though settlement progress has moved
    # the financial snapshot since; a conflicting replay fails unchanged.
    derived_finding = "fault" if body.fault_attributed_to_user_id else "no_fault"
    intent_hash = _intent_hash(body, derived_finding)
    if dispute.decided_at is not None:
        if dispute.decision_hash == intent_hash:
            return dispute_view(dispute, await _allocations_for(session, dispute.id))
        raise Conflict(details={"reason": "dispute_decision_conflict"})
    if dispute.status in {"RESOLVED", "CLOSED"}:
        raise Conflict(details={"reason": "dispute_closed"})

    _job, assignment, unit = await _lock_chain_for_dispute(session, dispute)
    unit_type = "work_day" if dispute.scope_type == "work_day" else "session"
    snapshot = await compute_snapshot(
        session,
        assignment,
        unit,
        unit_type,
        settings,
        lock_record=True,
        pre_dispute_state=dispute.pre_dispute_state,
    )
    fault_finding, _fault_str = _validate_decision(dispute, snapshot, body)
    if dispute.kind == "COMPLAINT":
        rows: list[dict[str, Any]] = []
        aggregates = {
            "eligible": 0,
            "protected": 0,
            "worker_new": 0,
            "employer": 0,
            "outstanding": 0,
        }
        exposure = 0
    else:
        rows, aggregates, exposure = compute_allocations(
            snapshot, decision_worker_pct(body.decision, body)
        )
    evidence_count, evidence_ids, message_ids = await _material_facts(session, dispute.id)
    payload = _decision_payload(
        body,
        fault_finding,
        rows,
        aggregates,
        exposure,
        evidence_count=evidence_count,
        evidence_ids=evidence_ids,
        message_ids=message_ids,
    )
    threshold = await _setting_int(settings, "MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE", 500000)
    cumulative = await _cumulative_exposure(session, assignment.id, now)
    approval = approvals.propose(
        session,
        operation=DECISION_OPERATION,
        target_type="dispute",
        target=dispute.id,
        payload=payload,
        maker=actor_id,
        reason=body.decision_note.strip()[:2000],
        now=now,
        amount_paise=exposure,
        related_assignment_id=assignment.id,
    )
    if exposure >= threshold or cumulative + exposure >= threshold:
        if maker.role != "super_admin":
            raise Forbidden(details={"reason": "threshold_requires_super_admin"})
        await session.flush()
        admin_audit(
            session,
            actor=actor_id,
            action="dispute.decision_proposed",
            entity="dispute",
            target=dispute.id,
            now=now,
            after={
                "approval_id": str(approval.id),
                "exposure_paise": exposure,
                "cumulative_paise": cumulative,
                "decision": body.decision,
            },
        )
        return {
            "state": "pending_checker",
            "approval_id": str(approval.id),
            "dispute_id": str(dispute.id),
            "exposure_paise": exposure,
            "requires_approval": True,
        }
    approval.state = "executed"
    approval.executed_by = actor_id
    approval.executed_at = now
    result = await _execute_decision_core(
        session,
        dispute=dispute,
        assignment=assignment,
        unit=unit,
        unit_type=unit_type,
        snapshot=snapshot,
        rows=rows,
        aggregates=aggregates,
        body=body,
        fault_finding=fault_finding,
        maker_id=actor_id,
        intent_hash=intent_hash,
        now=now,
        settings=settings,
    )
    result["approval_id"] = str(approval.id)
    result["state"] = "executed"
    return result


async def _lock_chain_for_dispute(
    session: TransactionSession, dispute: Dispute
) -> tuple[Job, BookingAssignment, Any]:
    if dispute.assignment_id is None:  # pragma: no cover - unit-scoped only
        raise Conflict(details={"reason": "dispute_scope_unsupported"})
    peek = await session.scalar(
        select(BookingAssignment.job_id).where(BookingAssignment.id == dispute.assignment_id)
    )
    if peek is None:
        raise NotFound()
    job = await session.scalar(select(Job).where(Job.id == peek).with_for_update())
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(BookingAssignment.id == dispute.assignment_id)
        .with_for_update()
    )
    if assignment is None:
        raise NotFound()
    if dispute.scope_type == "work_day":
        unit = await session.scalar(
            select(WorkDay).where(WorkDay.id == dispute.work_day_id).with_for_update()
        )
    else:
        unit = await session.scalar(
            select(HourlySession).where(HourlySession.id == dispute.session_id).with_for_update()
        )
    if job is None or unit is None:  # pragma: no cover - FK guarantees
        raise NotFound()
    return job, assignment, unit


async def _bound_dispute_approval(
    session: TransactionSession,
    dispute: Dispute,
    approval_id: uuid.UUID,
    *,
    state: str,
    now: dt.datetime,
) -> AdminActionApproval:
    approval = await session.scalar(
        select(AdminActionApproval)
        .where(
            AdminActionApproval.id == approval_id,
            AdminActionApproval.operation_type == DECISION_OPERATION,
            AdminActionApproval.target_id == dispute.id,
        )
        .with_for_update()
    )
    if approval is None:
        raise NotFound()
    return await approvals.bound_approval(
        session,
        approval_id,
        operation=DECISION_OPERATION,
        target=dispute.id,
        payload=dict(approval.approved_payload or {}),
        state=state,
        now=now,
    )


async def check_decision(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    approval_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    accept: bool,
    now: dt.datetime,
) -> dict[str, Any]:
    await admin_repo.lock_admin_changes(session)
    checker = await approvals.current_approver(session, actor_id, DISPUTES)
    if checker.role != "super_admin":
        raise Forbidden(details={"reason": "checker_requires_super_admin"})
    dispute = await _lock_dispute(session, dispute_id)
    if _coi_blocked(checker, dispute):
        raise Forbidden(details={"reason": "conflict_of_interest"})
    approval = await _bound_dispute_approval(
        session, dispute, approval_id, state="pending", now=now
    )
    await approvals.check(session, approval, actor_id, DISPUTES, accept=accept)
    admin_audit(
        session,
        actor=actor_id,
        action="dispute.decision_checked",
        entity="dispute",
        target=dispute.id,
        now=now,
        reason="checker_approved" if accept else "checker_rejected",
        after={"approval_id": str(approval.id), "accepted": accept},
    )
    return {
        "approval_id": str(approval.id),
        "state": approval.state,
        "dispute_id": str(dispute.id),
    }


async def execute_decision(
    session: TransactionSession,
    dispute_id: uuid.UUID,
    approval_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any,
) -> dict[str, Any]:
    await admin_repo.lock_admin_changes(session)
    executor = await approvals.current_approver(session, actor_id, DISPUTES)
    if executor.role != "super_admin":
        raise Forbidden(details={"reason": "checker_requires_super_admin"})
    dispute = await _lock_dispute(session, dispute_id)
    if _coi_blocked(executor, dispute):
        raise Forbidden(details={"reason": "conflict_of_interest"})
    approval = await _bound_dispute_approval(
        session, dispute, approval_id, state="approved", now=now
    )
    approval_maker = await session.scalar(
        select(AdminUser).where(AdminUser.id == approval.maker_admin_id)
    )
    if _coi_blocked(approval_maker, dispute):
        raise Forbidden(details={"reason": "conflict_of_interest"})
    payload = dict(approval.approved_payload or {})
    if dispute.decided_at is not None:
        raise Conflict(details={"reason": "dispute_already_decided"})
    _job, assignment, unit = await _lock_chain_for_dispute(session, dispute)
    unit_type = "work_day" if dispute.scope_type == "work_day" else "session"
    snapshot = await compute_snapshot(
        session,
        assignment,
        unit,
        unit_type,
        settings,
        lock_record=True,
        pre_dispute_state=dispute.pre_dispute_state,
    )

    body = AdminDecide(
        decision=cast(Any, payload["decision"]),
        split_worker_pct=cast("int | None", payload.get("split_worker_pct")),
        neutral_worker_pct=cast("int | None", payload.get("neutral_worker_pct")),
        fault_attributed_to_user_id=cast(
            "uuid.UUID | None", payload.get("fault_attributed_to_user_id")
        ),
        frivolous=bool(payload.get("frivolous", False)),
        decision_note=cast(str, payload.get("decision_note", "")),
        evidence_assessment=cast(str, payload.get("evidence_assessment", "")),
    )
    fault_finding, _ = _validate_decision(dispute, snapshot, body)
    if dispute.kind == "COMPLAINT":
        rows: list[dict[str, Any]] = []
        aggregates = {
            "eligible": 0,
            "protected": 0,
            "worker_new": 0,
            "employer": 0,
            "outstanding": 0,
        }
    else:
        rows, aggregates, _exposure = compute_allocations(
            snapshot, decision_worker_pct(body.decision, body)
        )
    fresh_count, fresh_evidence_ids, fresh_message_ids = await _material_facts(session, dispute.id)
    fresh = _decision_payload(
        body,
        fault_finding,
        rows,
        aggregates,
        cast(int, payload.get("exposure_paise", 0)),
        evidence_count=fresh_count,
        evidence_ids=fresh_evidence_ids,
        message_ids=fresh_message_ids,
    )
    if (
        fresh["evidence_count"] != payload.get("evidence_count")
        or fresh["evidence_ids"] != payload.get("evidence_ids")
        or fresh["message_ids"] != payload.get("message_ids")
        or fresh["allocations"] != payload.get("allocations")
    ) or (
        fresh["eligible_paise"],
        fresh["worker_new_paise"],
        fresh["employer_paise"],
        fresh["outstanding_paise"],
    ) != (
        payload.get("eligible_paise"),
        payload.get("worker_new_paise"),
        payload.get("employer_paise"),
        payload.get("outstanding_paise"),
    ):
        admin_audit(
            session,
            actor=actor_id,
            action="dispute.decision_stale",
            entity="dispute",
            target=dispute.id,
            now=now,
            after={"approval_id": str(approval.id)},
        )
        raise Conflict(details={"reason": "decision_facts_changed"})
    await approvals.consume(session, approval, actor_id, DISPUTES, now)
    result = await _execute_decision_core(
        session,
        dispute=dispute,
        assignment=assignment,
        unit=unit,
        unit_type=unit_type,
        snapshot=snapshot,
        rows=rows,
        aggregates=aggregates,
        body=body,
        fault_finding=fault_finding,
        maker_id=approval.maker_admin_id,
        intent_hash=_intent_hash(body, fault_finding),
        now=now,
        settings=settings,
    )
    result["approval_id"] = str(approval.id)
    result["state"] = "executed"
    return result
