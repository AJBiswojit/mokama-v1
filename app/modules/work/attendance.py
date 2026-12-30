"""Independent attendance adjudication for hourly employer cancellations (owner-approved).

Only an explicit, attributable determination can establish trusted arrival for the D-16-O
post-arrival guarantee. The following never qualify on their own: ON_THE_WAY, worker
self-report, unverified coordinates, employer silence, merely raising a dispute, a generic
dispute outcome, free-text comments, AI output, or any decision that is not an attendance
determination for this exact session.

Flow (reuses ``AdminActionApproval`` from the existing maker/checker foundation):

1. ``propose_finding``: an authorized adjudicator (``disputes.manage``) proposes a
   determination. The proposal is bound to the exact session, assignment, optional dispute,
   evidence digest and a material-facts digest of the session at proposal time.
2. ``decide_finding``: an independent active super-admin checker (never the maker, never a
   party or linked account) accepts or rejects. Acceptance re-verifies the request hash, the
   approval state and expiry, and the material digest. A changed session invalidates the
   approval before execution. Execution writes one immutable finding and applies the money
   effect through the existing obligation paths, so ESCROW and RECORD_ONLY stay balanced.

Recent TOTP is enforced at the router boundary (``authorized(DISPUTES, recent=True)``),
exactly as for dispute decisions. Money is never settled by a finding alone.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import func, select

from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.core.idempotency import canonical_body
from app.core.security import sha256_hex
from app.core.uow import TransactionSession
from app.db.models.disputes import Dispute
from app.db.models.identity import AdminActionApproval
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.work import HourlyAttendanceFinding, HourlySession, HourlySessionEvent
from app.modules.admin_auth import repository as admin_repo
from app.modules.admin_auth.audit import audit as admin_audit
from app.modules.admin_auth.permissions import DISPUTES
from app.modules.admin_console import approvals
from app.modules.payments.policy import hourly_amount, split
from app.modules.work.hourly_lifecycle import (
    _held_guarantee_paise,
    _released_by_tranche_kind,
    cancellation_obligation_paise,
    ensure_protected_obligation,
)

OPERATION = "hourly_attendance_finding"
QUALIFYING = "QUALIFYING_ARRIVAL"
NOT_ESTABLISHED = "NOT_ESTABLISHED"
MAX_EVIDENCE_REFS = 20
MAX_EVIDENCE_REF_CHARS = 200
SCHEDULE_TOLERANCE = dt.timedelta(hours=1)
CANCEL_REASONS = ("employer_cancel_compensation", "employer_cancel_compensation_hold")
FINDING_EVENT_MARK = "attendance_finding_"

Determination = Literal["QUALIFYING_ARRIVAL", "NOT_ESTABLISHED"]


@dataclass(frozen=True, slots=True)
class SessionFacts:
    """The material facts a finding depends on. Any change invalidates a pending approval."""

    status: str
    clock_in_at: dt.datetime | None
    clock_out_at: dt.datetime | None
    payable_minutes: int | None
    computed_amount_paise: int
    rate_per_hour_paise: int
    max_minutes: int
    payment_state: str
    payment_settled_at: dt.datetime | None
    cancelled_at: dt.datetime | None
    obligation_paise: int


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _digest(value: object) -> str:
    return sha256_hex(canonical_body(value))


def evidence_digest(refs: list[str]) -> str:
    return _digest(["evidence", sorted(refs)])


async def cancellation_instant(
    session: TransactionSession, session_id: uuid.UUID
) -> dt.datetime | None:
    """The instant of the employer cancellation that created the obligation, if any."""
    # Finding-authored events reuse the obligation reasons, so they are excluded here.
    # Only the cancellation transition itself establishes a cancellation occurrence.
    value: dt.datetime | None = await session.scalar(
        select(func.min(HourlySessionEvent.created_at)).where(
            HourlySessionEvent.session_id == session_id,
            HourlySessionEvent.reason.in_(CANCEL_REASONS),
            ~HourlySessionEvent.event_key.like(f"%:{FINDING_EVENT_MARK}%"),
        )
    )
    return value


async def session_facts(session: TransactionSession, hourly: HourlySession) -> SessionFacts:
    return SessionFacts(
        status=hourly.status,
        clock_in_at=hourly.clock_in_at,
        clock_out_at=hourly.clock_out_at,
        payable_minutes=hourly.payable_minutes,
        computed_amount_paise=int(hourly.computed_amount_paise),
        rate_per_hour_paise=int(hourly.rate_per_hour_paise),
        max_minutes=int(hourly.max_minutes),
        payment_state=hourly.payment_state,
        payment_settled_at=hourly.payment_settled_at,
        cancelled_at=await cancellation_instant(session, hourly.id),
        obligation_paise=await cancellation_obligation_paise(session, hourly.id),
    )


def material_digest(facts: SessionFacts) -> str:
    return _digest(
        [
            "hourly-attendance-material",
            facts.status,
            _iso(facts.clock_in_at),
            _iso(facts.clock_out_at),
            facts.payable_minutes,
            facts.computed_amount_paise,
            facts.rate_per_hour_paise,
            facts.max_minutes,
            facts.payment_state,
            _iso(facts.payment_settled_at),
            _iso(facts.cancelled_at),
            facts.obligation_paise,
        ]
    )


def _parties(assignment: BookingAssignment, job: Job) -> set[uuid.UUID]:
    return {assignment.worker_id, job.employer_id}


async def _coi_blocked(
    session: TransactionSession, admin: Any, assignment: BookingAssignment, job: Job
) -> bool:
    """An admin who is a party, or linked to a party, may never propose or check."""
    parties = _parties(assignment, job)
    if admin.id in parties:
        return True
    return admin.linked_user_id is not None and admin.linked_user_id in parties


async def _lock_session(
    session: TransactionSession, session_id: uuid.UUID
) -> tuple[HourlySession, BookingAssignment, Job]:
    hourly = await session.raw.get(HourlySession, session_id, with_for_update=True)
    if hourly is None:
        raise NotFound()
    assignment = await session.raw.get_one(BookingAssignment, hourly.assignment_id)
    job = await session.raw.get_one(Job, assignment.job_id)
    return hourly, assignment, job


def _validate_refs(refs: list[str]) -> list[str]:
    cleaned = [ref.strip() for ref in refs]
    if not 1 <= len(cleaned) <= MAX_EVIDENCE_REFS:
        raise ValidationFailed(details={"errors": [{"field": "evidence_refs", "reason": "count"}]})
    for ref in cleaned:
        if not 1 <= len(ref) <= MAX_EVIDENCE_REF_CHARS or "://" in ref:
            # A reference names an immutable evidence record. Raw URLs, signed links and
            # free text are never stored as evidence.
            raise ValidationFailed(
                details={"errors": [{"field": "evidence_refs", "reason": "format"}]}
            )
    if len(set(cleaned)) != len(cleaned):
        raise ValidationFailed(
            details={"errors": [{"field": "evidence_refs", "reason": "duplicate"}]}
        )
    return sorted(cleaned)


def _validate_arrival(
    arrival: dt.datetime | None,
    hourly: HourlySession,
    cancelled_at: dt.datetime | None,
    now: dt.datetime,
) -> None:
    if arrival is None:
        raise ValidationFailed(
            details={"errors": [{"field": "qualifying_arrival_at", "reason": "required"}]}
        )
    if arrival.tzinfo is None:
        raise ValidationFailed(
            details={"errors": [{"field": "qualifying_arrival_at", "reason": "timezone"}]}
        )
    if arrival > now:
        raise Conflict(details={"reason": "arrival_in_future"})
    if (
        arrival < hourly.scheduled_start_at - SCHEDULE_TOLERANCE
        or arrival > hourly.scheduled_end_at
    ):
        raise Conflict(details={"reason": "arrival_outside_booking_window"})
    if hourly.clock_out_at is not None and arrival > hourly.clock_out_at:
        raise Conflict(details={"reason": "arrival_after_clock_out"})
    if cancelled_at is not None and arrival > cancelled_at:
        # Attendance after the cancellation can never establish the guarantee.
        raise Conflict(details={"reason": "arrival_after_cancellation"})


async def propose_finding(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    session_id: uuid.UUID,
    determination: Determination,
    qualifying_arrival_at: dt.datetime | None,
    evidence_refs: list[str],
    reason: str,
    dispute_id: uuid.UUID | None,
    now: dt.datetime,
) -> dict[str, Any]:
    """Create a pending, checkable proposal. Nothing money-bearing changes here."""
    await admin_repo.lock_admin_changes(session)
    maker = await approvals.current_approver(session, actor, DISPUTES)
    hourly, assignment, job = await _lock_session(session, session_id)
    if await _coi_blocked(session, maker, assignment, job):
        raise Forbidden(details={"reason": "conflict_of_interest"})
    if await cancellation_instant(session, hourly.id) is None:
        # A finding is bound to a real cancellation occurrence, never to a bare session.
        raise Conflict(details={"reason": "no_cancellation_occurrence"})
    if determination not in (QUALIFYING, NOT_ESTABLISHED):
        raise ValidationFailed(
            details={"errors": [{"field": "determination", "reason": "invalid"}]}
        )
    reason = reason.strip()
    if not 1 <= len(reason) <= 2000:
        raise ValidationFailed(details={"errors": [{"field": "reason", "reason": "length"}]})
    if await session.scalar(
        select(HourlyAttendanceFinding.id).where(HourlyAttendanceFinding.session_id == hourly.id)
    ):
        raise Conflict(details={"reason": "finding_already_effective"})
    if await session.scalar(
        select(AdminActionApproval.id).where(
            AdminActionApproval.operation_type == OPERATION,
            AdminActionApproval.target_id == hourly.id,
            AdminActionApproval.state == "pending",
            AdminActionApproval.expires_at > now,
        )
    ):
        raise Conflict(details={"reason": "pending_finding_exists"})

    refs = _validate_refs(evidence_refs)
    facts = await session_facts(session, hourly)
    if determination == QUALIFYING:
        _validate_arrival(qualifying_arrival_at, hourly, facts.cancelled_at, now)
        arrival_value: str | None = _iso(qualifying_arrival_at)
    else:
        if qualifying_arrival_at is not None:
            raise ValidationFailed(
                details={"errors": [{"field": "qualifying_arrival_at", "reason": "must_be_absent"}]}
            )
        arrival_value = None

    if dispute_id is not None:
        dispute = await session.raw.get(Dispute, dispute_id)
        if dispute is None or dispute.session_id != hourly.id:
            raise Conflict(details={"reason": "dispute_not_for_session"})

    pct = int(assignment.terms_snapshot.get("cancel_after_arrival_pct", 50))
    payload: dict[str, object] = {
        "session_id": str(hourly.id),
        "assignment_id": str(assignment.id),
        "dispute_id": str(dispute_id) if dispute_id else None,
        "determination": determination,
        "qualifying_arrival_at": arrival_value,
        "evidence_refs": refs,
        "evidence_digest": evidence_digest(refs),
        "material_digest": material_digest(facts),
        "policy": {
            "rule": "D-16-O",
            "cancel_after_arrival_pct": pct,
            "source": "assignment.terms_snapshot",
        },
    }
    approval = approvals.propose(
        session,
        operation=OPERATION,
        target_type="hourly_session",
        target=hourly.id,
        payload=payload,
        maker=actor,
        reason=reason,
        now=now,
        related_assignment_id=assignment.id,
    )
    await session.flush()
    admin_audit(
        session,
        actor=actor,
        action="hourly_attendance.proposed",
        entity="hourly_session",
        target=hourly.id,
        now=now,
        after={"approval_id": str(approval.id), "determination": determination},
    )
    return {
        "approval_id": str(approval.id),
        "session_id": str(hourly.id),
        "determination": determination,
        "expires_at": approval.expires_at.isoformat(),
        "state": approval.state,
    }


async def decide_finding(
    session: TransactionSession,
    *,
    actor: uuid.UUID,
    approval_id: uuid.UUID,
    accept: bool,
    now: dt.datetime,
) -> dict[str, Any]:
    """Independent checker decision. Acceptance executes exactly once or changes nothing."""
    await admin_repo.lock_admin_changes(session)
    checker = await approvals.current_approver(session, actor, DISPUTES)
    if checker.role != "super_admin":  # AdminRole.SUPER_ADMIN
        raise Forbidden(details={"reason": "checker_requires_super_admin"})
    approval = await session.scalar(
        select(AdminActionApproval)
        .where(
            AdminActionApproval.id == approval_id, AdminActionApproval.operation_type == OPERATION
        )
        .with_for_update()
    )
    if approval is None:
        raise NotFound()
    session_id = approval.target_id
    hourly, assignment, job = await _lock_session(session, session_id)
    if await _coi_blocked(session, checker, assignment, job):
        raise Forbidden(details={"reason": "conflict_of_interest"})
    payload = dict(approval.approved_payload or {})
    await approvals.bound_approval(
        session,
        approval_id,
        operation=OPERATION,
        target=hourly.id,
        payload=payload,
        state="pending",
        now=now,
    )
    if not accept:
        await approvals.check(session, approval, actor, DISPUTES, accept=False)
        await session.flush()
        admin_audit(
            session,
            actor=actor,
            action="hourly_attendance.rejected",
            entity="hourly_session",
            target=hourly.id,
            now=now,
            after={"approval_id": str(approval.id)},
        )
        return {"approval_id": str(approval.id), "state": "rejected"}

    facts = await session_facts(session, hourly)
    if material_digest(facts) != payload.get("material_digest"):
        # Material facts moved after the proposal: the approval is stale. Refuse the
        # execution; the maker must propose again against the current facts.
        raise Conflict(details={"reason": "stale_material_changed"})
    if await session.scalar(
        select(HourlyAttendanceFinding.id).where(HourlyAttendanceFinding.session_id == hourly.id)
    ):
        raise Conflict(details={"reason": "finding_already_effective"})

    await approvals.check(session, approval, actor, DISPUTES, accept=True)
    # Flush the checker decision before consuming, so each database transition is valid.
    await session.flush()
    # Consume before any finding row exists: the database accepts a finding only when its
    # approval is already executed (provenance trigger, migration 0012).
    await approvals.consume(session, approval, actor, DISPUTES, now)
    determination = str(payload["determination"])
    arrival_raw = payload.get("qualifying_arrival_at")
    arrival = dt.datetime.fromisoformat(str(arrival_raw)) if arrival_raw else None
    finding_id = uuid.uuid4()
    money_effect = await _apply_money_effect(
        session,
        hourly=hourly,
        assignment=assignment,
        determination=determination,
        arrival=arrival,
        finding_id=finding_id,
        now=now,
    )
    session.raw.add(
        HourlyAttendanceFinding(
            id=finding_id,
            session_id=hourly.id,
            assignment_id=assignment.id,
            dispute_id=uuid.UUID(str(payload["dispute_id"])) if payload.get("dispute_id") else None,
            approval_id=approval.id,
            determination=determination,
            qualifying_arrival_at=arrival,
            evidence_refs=list(payload["evidence_refs"]),
            evidence_digest=str(payload["evidence_digest"]),
            material_digest=str(payload["material_digest"]),
            reason=approval.reason,
            policy_provenance=dict(payload["policy"]),
            money_effect=money_effect,
            maker_admin_id=approval.maker_admin_id,
            checker_admin_id=actor,
            idempotency_key=f"hourly_attendance:{hourly.id}:{approval.id}",
            decided_at=now,
            executed_at=now,
        )
    )
    admin_audit(
        session,
        actor=actor,
        action="hourly_attendance.executed",
        entity="hourly_session",
        target=hourly.id,
        now=now,
        after={
            "approval_id": str(approval.id),
            "finding_id": str(finding_id),
            "determination": determination,
            "money_effect": money_effect,
        },
    )
    return {
        "approval_id": str(approval.id),
        "finding_id": str(finding_id),
        "state": "executed",
        "money_effect": money_effect,
    }


async def _settled(session: TransactionSession, hourly: HourlySession) -> bool:
    if hourly.status == "PAID" or hourly.payment_settled_at is not None:
        return True
    released = await _released_by_tranche_kind(session, hourly.id)
    return released.get("hourly", 0) > 0


async def _apply_money_effect(
    session: TransactionSession,
    *,
    hourly: HourlySession,
    assignment: BookingAssignment,
    determination: str,
    arrival: dt.datetime | None,
    finding_id: uuid.UUID,
    now: dt.datetime,
) -> str:
    """Protected entitlement for an unresolved cancellation; never a settlement.

    * Negative determinations and non-cancelled sessions change no money.
    * Settled money (paid, released, or ``payment_settled_at``) is never reversed or
      topped up here. It is reported as ``none_settled_review`` for an authorized review.
    * Otherwise protected = max(earned, 50% of the immutable base). The protected amount is
      appended as evidence (never edited), and RECORD_ONLY reconciles its obligations to it.
      ESCROW approval releases the protected base from the session's own base tranche.
    """
    if determination != QUALIFYING or arrival is None:
        return "none_negative"
    cancelled_at = await cancellation_instant(session, hourly.id)
    if cancelled_at is None:
        return "none_not_cancelled"
    if await _settled(session, hourly):
        return "none_settled_review"

    pct = int(assignment.terms_snapshot.get("cancel_after_arrival_pct", 50))
    base = int(hourly.computed_amount_paise)
    guarantee = min(split(base, pct)[0], base) if pct else 0
    earned = (
        hourly_amount(int(hourly.rate_per_hour_paise), int(hourly.payable_minutes))
        if hourly.clock_out_at is not None and hourly.payable_minutes is not None
        else 0
    )
    protected = max(earned, guarantee)
    current = max(
        await _held_guarantee_paise(session, hourly.id),
        await cancellation_obligation_paise(session, hourly.id),
    )
    if protected > current:
        evidence = {
            "kind": "attendance_finding_guarantee",
            "finding_id": str(finding_id),
            "session_id": str(hourly.id),
            "assignment_id": str(assignment.id),
            "original_wage_paise": base,
            "total_earned_paise": earned,
            "base_release_paise": guarantee,
            "obligation_paise": protected,
            "policy_source": f"attendance_finding:cancel_after_arrival_pct:{pct}",
            "qualifying_arrival_at": arrival.isoformat(),
        }
        for reason, key in (
            ("employer_cancel_compensation_hold", "hold"),
            ("employer_cancel_compensation", "obligation"),
        ):
            session.raw.add(
                HourlySessionEvent(
                    session_id=hourly.id,
                    assignment_id=assignment.id,
                    event_key=f"hourly:{hourly.id}:{FINDING_EVENT_MARK}{key}:{finding_id}",
                    before_status=hourly.status,
                    after_status=hourly.status,
                    actor_type="admin",
                    actor_id=None,
                    reason=reason,
                    evidence=evidence,
                    created_at=now,
                )
            )
        await session.flush()
    if assignment.payment_mode == "RECORD_ONLY":
        await ensure_protected_obligation(
            session, assignment=assignment, hourly=hourly, protected=protected, now=now
        )
        return "record_only_topup" if protected > current else "none_not_cancelled"
    return "held_protected_floor" if protected > current else "none_not_cancelled"
