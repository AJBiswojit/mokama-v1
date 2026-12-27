"""Durable lifecycle transitions for Prompt 16 hourly work execution.

Reuses the existing bootstrap-created ``HourlySession``, ``HourlySessionEvent``,
``ArrivalCheck``, ``WageProposal``, and canonical Part M row-lock ordering
(job -> assignment -> hourly_session -> proposal). No external provider calls
happen inside database transactions.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict, Forbidden
from app.core.uow import TransactionSession
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.work import ArrivalCheck, HourlySession, HourlySessionEvent, WageProposal
from app.modules.work.hourly import (
    CLOCK_IN_AUTO_CONFIRM_MINUTES,
    SessionTransitionError,
    clock_in_window_opens_at,
    compute_hourly_accounting,
    hourly_amount,
    no_show_cutoff,
    no_show_policy_seconds,
    require_transition,
    round_worked_minutes,
)
from app.modules.work.repository import lock_actor_role, lock_hourly_chain
from app.modules.work.state import haversine_distance_m


async def _append_event(
    session: TransactionSession,
    *,
    hourly: HourlySession,
    event_key: str,
    before_status: str | None,
    after_status: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    reason: str | None,
    now: dt.datetime,
) -> bool:
    """Append an idempotent immutable HourlySessionEvent; returns True if inserted."""
    stmt = (
        insert(HourlySessionEvent)
        .values(
            id=uuid.uuid4(),
            session_id=hourly.id,
            assignment_id=hourly.assignment_id,
            event_key=event_key,
            before_status=before_status,
            after_status=after_status,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[HourlySessionEvent.event_key])
    )
    result = await session.execute(stmt)
    return bool(result.rowcount)


def _require_worker(assignment: BookingAssignment, actor_id: uuid.UUID) -> None:
    if assignment.worker_id != actor_id:
        raise Forbidden(details={"reason": "not_assignment_worker"})


def _require_employer(job: Job, actor_id: uuid.UUID) -> None:
    if job.employer_id != actor_id:
        raise Forbidden(details={"reason": "not_job_employer"})


def _transition(hourly: HourlySession, target: str) -> str:
    previous = hourly.status
    try:
        require_transition(previous, target)
    except SessionTransitionError as exc:
        raise Conflict(
            details={"reason": "invalid_session_transition", "from": previous, "to": target}
        ) from exc
    hourly.status = target
    return previous


def _snapshot_policy(assignment: BookingAssignment) -> tuple[int, int]:
    terms = assignment.terms_snapshot or {}
    return no_show_policy_seconds(terms)


def serialize_session(hourly: HourlySession, *, assignment: BookingAssignment) -> dict[str, Any]:
    """Allowlisted party-only projection of an HourlySession."""
    worked = hourly.worked_minutes or 0
    accounting = compute_hourly_accounting(
        scheduled_start_at=hourly.scheduled_start_at,
        scheduled_end_at=hourly.scheduled_end_at,
        contracted_max_minutes=hourly.max_minutes,
        originally_funded_minutes=hourly.max_minutes,
        worked_minutes=worked,
        rate_per_hour_paise=hourly.rate_per_hour_paise,
        approved_minutes=hourly.approved_minutes,
    )
    return {
        "id": str(hourly.id),
        "assignment_id": str(hourly.assignment_id),
        "job_id": str(hourly.job_id),
        "work_date": hourly.work_date.isoformat(),
        "scheduled_start_at": hourly.scheduled_start_at.isoformat(),
        "scheduled_end_at": hourly.scheduled_end_at.isoformat(),
        "status": hourly.status,
        "payment_state": hourly.payment_state,
        "on_the_way_at": hourly.on_the_way_at.isoformat() if hourly.on_the_way_at else None,
        "clock_in_at": hourly.clock_in_at.isoformat() if hourly.clock_in_at else None,
        "clock_in_confirmed_at": (
            hourly.clock_in_confirmed_at.isoformat() if hourly.clock_in_confirmed_at else None
        ),
        "clock_in_confirmed_by": hourly.clock_in_confirmed_by,
        "clock_out_at": hourly.clock_out_at.isoformat() if hourly.clock_out_at else None,
        "max_minutes": hourly.max_minutes,
        "funded_minutes": accounting.funded_minutes,
        "worked_minutes": hourly.worked_minutes,
        "approved_minutes": hourly.approved_minutes,
        "applicable_funded_payable_minutes": accounting.applicable_funded_payable_minutes,
        "outstanding_overage_minutes": accounting.outstanding_overage_minutes,
        "rate_per_hour_paise": hourly.rate_per_hour_paise,
        "computed_amount_paise": hourly.computed_amount_paise,
        "wage_adjustment_paise": hourly.wage_adjustment_paise,
        "final_amount_paise": hourly.final_amount_paise,
        "base_payable_paise": accounting.base_payable_paise,
        "overage_payable_paise": accounting.overage_payable_paise,
        "total_earned_paise": accounting.total_earned_paise,
        "approved_at": hourly.approved_at.isoformat() if hourly.approved_at else None,
        "approved_by": hourly.approved_by,
        "no_show_declared_at": (
            hourly.no_show_declared_at.isoformat() if hourly.no_show_declared_at else None
        ),
        "response_overdue": hourly.response_overdue,
        "payment_mode": assignment.payment_mode,
    }


async def hourly_session_view(
    session: TransactionSession, *, session_id: uuid.UUID, actor_id: uuid.UUID
) -> dict[str, Any]:
    """Party-only read view; suspended workers retain read/wage access."""
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if actor_id not in {assignment.worker_id, job.employer_id}:
        raise Forbidden(details={"reason": "not_session_party"})
    return serialize_session(hourly, assignment=assignment)


async def on_the_way(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> dict[str, Any]:
    """Optional transit signal. Does not establish presence or payable work."""
    _job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    if hourly.status == "ON_THE_WAY":
        return serialize_session(hourly, assignment=assignment)
    before = _transition(hourly, "ON_THE_WAY")
    hourly.on_the_way_at = now
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:on_the_way",
        before_status=before,
        after_status="ON_THE_WAY",
        actor_type="worker",
        actor_id=actor_id,
        reason="worker_on_the_way",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def clock_in(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime,
    latitude: float | None = None,
    longitude: float | None = None,
    location_check_enabled: bool = False,
    location_radius_m: int = 500,
) -> dict[str, Any]:
    """Server-timestamped clock-in within [start-60m, no_show_cutoff)."""
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    if hourly.status != "SCHEDULED" and hourly.status != "ON_THE_WAY":
        raise Conflict(
            details={"reason": "already_clocked_in_or_invalid", "status": hourly.status}
        )
    if now < clock_in_window_opens_at(hourly.scheduled_start_at):
        raise Conflict(details={"reason": "clock_in_window_not_open"})
    declare_s, _reminder_s = _snapshot_policy(assignment)
    cutoff = no_show_cutoff(hourly.scheduled_start_at, hourly.scheduled_end_at, declare_s)
    if now >= cutoff:
        raise Conflict(details={"reason": "clock_in_after_no_show_cutoff"})

    before = _transition(hourly, "CLOCKED_IN")
    hourly.clock_in_at = now
    hourly.updated_at = now
    if job.status == "BOOKED":
        job.status = "IN_PROGRESS"
        job.updated_at = now
    if assignment.status == "booked":
        assignment.status = "in_progress"
        assignment.updated_at = now

    if (
        location_check_enabled
        and latitude is not None
        and longitude is not None
        and job.site_latitude is not None
        and job.site_longitude is not None
    ):
        distance = haversine_distance_m(latitude, longitude, job.site_latitude, job.site_longitude)
        session.raw.add(
            ArrivalCheck(
                id=uuid.uuid4(),
                assignment_id=hourly.assignment_id,
                session_id=hourly.id,
                distance_m=distance,
                within_radius=distance <= location_radius_m,
                captured_at=now,
                result_evidence={"radius_m": location_radius_m},
                created_at=now,
            )
        )

    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:clock_in",
        before_status=before,
        after_status="CLOCKED_IN",
        actor_type="worker",
        actor_id=actor_id,
        reason="worker_clocked_in",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def confirm_clock_in(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_type: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Employer confirmation or system auto-confirm after 30 minutes."""
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if actor_type == "employer":
        if actor_id is None:
            raise Forbidden(details={"reason": "missing_actor"})
        _require_employer(job, actor_id)
        await lock_actor_role(session, actor_id, "employer")
    if hourly.status != "CLOCKED_IN":
        raise Conflict(details={"reason": "session_not_clocked_in", "status": hourly.status})
    if hourly.clock_in_confirmed_at is not None:
        return serialize_session(hourly, assignment=assignment)
    if (
        actor_type == "system"
        and hourly.clock_in_at is not None
        and now < hourly.clock_in_at + dt.timedelta(minutes=CLOCK_IN_AUTO_CONFIRM_MINUTES)
    ):
        raise Conflict(details={"reason": "auto_confirm_not_due"})
    hourly.clock_in_confirmed_at = now
    hourly.clock_in_confirmed_by = actor_type
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:clock_in_confirmed",
        before_status="CLOCKED_IN",
        after_status="CLOCKED_IN",
        actor_type=actor_type,
        actor_id=actor_id,
        reason=(
            "clock_in_auto_confirmed_workflow_marker"
            if actor_type == "system"
            else "clock_in_confirmed_by_employer"
        ),
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def clock_out(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> dict[str, Any]:
    """Server-timestamped clock-out; computes ROUND_HALF_UP worked_minutes."""
    _job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    if hourly.status != "CLOCKED_IN" or hourly.clock_in_at is None:
        raise Conflict(details={"reason": "clock_out_requires_clock_in", "status": hourly.status})
    try:
        worked = round_worked_minutes(hourly.clock_in_at, now)
    except ValueError as exc:
        raise Conflict(details={"reason": "invalid_clock_out_duration"}) from exc

    before = _transition(hourly, "CLOCKED_OUT")
    hourly.clock_out_at = now
    hourly.worked_minutes = worked
    payable_min = min(worked, hourly.max_minutes)
    hourly.computed_amount_paise = hourly_amount(hourly.rate_per_hour_paise, payable_min)
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:clock_out",
        before_status=before,
        after_status="CLOCKED_OUT",
        actor_type="worker",
        actor_id=actor_id,
        reason="zero_duration_rounded_review_required" if worked == 0 else "worker_clocked_out",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def approve(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_type: str,
    now: dt.datetime,
    approved_minutes: int | None = None,
    bonus_paise: int = 0,
) -> dict[str, Any]:
    """Approve hourly session. Unilateral reductions are strictly forbidden."""
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if actor_type == "employer":
        if actor_id is None:
            raise Forbidden(details={"reason": "missing_actor"})
        _require_employer(job, actor_id)
        await lock_actor_role(session, actor_id, "employer")
    if hourly.status == "DISPUTED":
        raise Conflict(details={"reason": "session_disputed"})
    if hourly.status in {"APPROVED", "AUTO_APPROVED"}:
        return serialize_session(hourly, assignment=assignment)
    if hourly.status != "CLOCKED_OUT" or hourly.worked_minutes is None:
        raise Conflict(details={"reason": "session_not_clocked_out", "status": hourly.status})
    if hourly.worked_minutes == 0:
        raise Conflict(details={"reason": "zero_rounded_minutes_requires_review"})

    pending_reduction = await session.scalar(
        select(WageProposal).where(
            WageProposal.session_id == hourly.id,
            WageProposal.status == "PENDING",
            WageProposal.kind == "reduce",
        )
    )
    if actor_type == "system" and pending_reduction is not None:
        pending_reduction.status = "EXPIRED"
        pending_reduction.updated_at = now

    target_minutes = hourly.worked_minutes if approved_minutes is None else approved_minutes
    if target_minutes < hourly.worked_minutes:
        accepted = await session.scalar(
            select(WageProposal).where(
                WageProposal.session_id == hourly.id,
                WageProposal.status == "ACCEPTED",
                WageProposal.kind == "reduce",
            )
        )
        if accepted is None:
            raise Conflict(details={"reason": "unilateral_reduction_forbidden"})

    target_status = "AUTO_APPROVED" if actor_type == "system" else "APPROVED"
    before = _transition(hourly, target_status)
    hourly.approved_minutes = target_minutes
    hourly.approved_at = now
    hourly.approved_by = actor_type
    base_paise = hourly_amount(hourly.rate_per_hour_paise, min(target_minutes, hourly.max_minutes))
    hourly.final_amount_paise = base_paise + hourly.wage_adjustment_paise + bonus_paise
    if assignment.payment_mode == "RECORD_ONLY":
        hourly.payment_state = "DUE"
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:approved",
        before_status=before,
        after_status=target_status,
        actor_type=actor_type,
        actor_id=actor_id,
        reason="auto_approved_silent_review" if actor_type == "system" else "employer_approved",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def declare_no_show(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_type: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Declare NO_SHOW at/after frozen cutoff when no clock-in occurred."""
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if actor_type == "employer":
        if actor_id is None:
            raise Forbidden(details={"reason": "missing_actor"})
        _require_employer(job, actor_id)
        await lock_actor_role(session, actor_id, "employer")
    if hourly.status == "NO_SHOW":
        return serialize_session(hourly, assignment=assignment)
    if hourly.clock_in_at is not None or hourly.status not in {"SCHEDULED", "ON_THE_WAY"}:
        raise Conflict(details={"reason": "no_show_not_eligible", "status": hourly.status})
    declare_s, _reminder_s = _snapshot_policy(assignment)
    cutoff = no_show_cutoff(hourly.scheduled_start_at, hourly.scheduled_end_at, declare_s)
    if now < cutoff:
        raise Conflict(details={"reason": "no_show_cutoff_not_reached"})
    before = _transition(hourly, "NO_SHOW")
    hourly.no_show_declared_at = now
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:no_show_declared",
        before_status=before,
        after_status="NO_SHOW",
        actor_type=actor_type,
        actor_id=actor_id,
        reason="no_show_declared_after_cutoff",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def clock_out_reminder(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    now: dt.datetime,
) -> dict[str, Any]:
    """Scheduled reminder at shift end when clock-out is still missing.

    Never invents a clock-out timestamp or forfeits wages.
    """
    _job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if hourly.status != "CLOCKED_IN" or hourly.clock_out_at is not None:
        return serialize_session(hourly, assignment=assignment)
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:clock_out_reminder",
        before_status="CLOCKED_IN",
        after_status="CLOCKED_IN",
        actor_type="system",
        actor_id=None,
        reason="missing_clock_out_reminder",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def clock_out_overdue(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    now: dt.datetime,
) -> dict[str, Any]:
    """Escalate unresolved missing clock-out 24h after scheduled shift end.

    Flags ``response_overdue = True`` for support review without inventing
    worked hours or forfeiting wages.
    """
    _job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if hourly.status != "CLOCKED_IN" or hourly.clock_out_at is not None:
        return serialize_session(hourly, assignment=assignment)
    if not hourly.response_overdue:
        hourly.response_overdue = True
        hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:clock_out_overdue",
        before_status="CLOCKED_IN",
        after_status="CLOCKED_IN",
        actor_type="system",
        actor_id=None,
        reason="missing_clock_out_overdue_escalation",
        now=now,
    )
    return serialize_session(hourly, assignment=assignment)


async def propose_wage_adjustment(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: str,
    proposed_minutes: int | None,
    amount_paise: int,
    reason: str,
    expires_at: dt.datetime,
    now: dt.datetime,
) -> dict[str, Any]:
    """Create an hourly WageProposal with explicit minute-level provenance (D-16-B)."""
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_employer(job, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    if hourly.status != "CLOCKED_OUT" or hourly.worked_minutes is None:
        raise Conflict(details={"reason": "proposal_requires_clocked_out"})
    existing = await session.scalar(
        select(WageProposal).where(
            WageProposal.session_id == hourly.id,
            WageProposal.status == "PENDING",
        )
    )
    if existing is not None:
        raise Conflict(details={"reason": "pending_proposal_exists"})
    if kind == "reduce":
        if proposed_minutes is None or not 0 <= proposed_minutes < hourly.worked_minutes:
            raise Conflict(details={"reason": "invalid_proposed_minutes"})
        original_wage = hourly_amount(
            hourly.rate_per_hour_paise, min(hourly.worked_minutes, hourly.max_minutes)
        )
        proposed_wage = hourly_amount(
            hourly.rate_per_hour_paise, min(proposed_minutes, hourly.max_minutes)
        )
        expected_delta = original_wage - proposed_wage
        if amount_paise != expected_delta:
            raise Conflict(
                details={
                    "reason": "proposal_amount_mismatch",
                    "expected_paise": expected_delta,
                    "received_paise": amount_paise,
                }
            )
    proposal = WageProposal(
        id=uuid.uuid4(),
        assignment_id=hourly.assignment_id,
        session_id=hourly.id,
        proposed_by=actor_id,
        kind=kind,
        amount_paise=amount_paise,
        reason=reason,
        status="PENDING",
        expires_at=expires_at,
        created_at=now,
        updated_at=now,
    )
    session.raw.add(proposal)
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:proposal:{proposal.id}:created",
        before_status=hourly.status,
        after_status=hourly.status,
        actor_type="employer",
        actor_id=actor_id,
        reason=(
            f"wage_proposal:{kind}:recorded_min={hourly.worked_minutes}"
            f":proposed_min={proposed_minutes}:amount_paise={amount_paise}"
        ),
        now=now,
    )
    return {
        "id": str(proposal.id),
        "session_id": str(hourly.id),
        "assignment_id": str(assignment.id),
        "kind": proposal.kind,
        "recorded_minutes": hourly.worked_minutes,
        "proposed_minutes": proposed_minutes,
        "amount_paise": proposal.amount_paise,
        "status": proposal.status,
        "expires_at": proposal.expires_at.isoformat(),
    }


async def respond_wage_proposal(
    session: TransactionSession,
    *,
    proposal_id: uuid.UUID,
    actor_id: uuid.UUID,
    accept: bool,
    now: dt.datetime,
) -> dict[str, Any]:
    """Worker explicitly accepts or rejects an hourly WageProposal."""
    peek = (
        await session.execute(
            select(WageProposal.session_id).where(WageProposal.id == proposal_id)
        )
    ).one_or_none()
    if peek is None or peek.session_id is None:
        raise Conflict(details={"reason": "not_hourly_proposal"})
    _job, assignment, hourly = await lock_hourly_chain(session, peek.session_id)
    _require_worker(assignment, actor_id)
    proposal = await session.scalar(
        select(WageProposal).where(WageProposal.id == proposal_id).with_for_update()
    )
    if proposal is None or proposal.status != "PENDING":
        raise Conflict(details={"reason": "proposal_not_pending"})
    if now >= proposal.expires_at:
        proposal.status = "EXPIRED"
        proposal.updated_at = now
        raise Conflict(details={"reason": "proposal_expired"})

    proposal.status = "ACCEPTED" if accept else "REJECTED"
    proposal.responded_at = now
    proposal.responded_by = actor_id
    proposal.updated_at = now
    if accept:
        if proposal.kind == "reduce":
            hourly.wage_adjustment_paise -= proposal.amount_paise
        else:
            hourly.wage_adjustment_paise += proposal.amount_paise
        hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:proposal:{proposal.id}:{proposal.status.lower()}",
        before_status=hourly.status,
        after_status=hourly.status,
        actor_type="worker",
        actor_id=actor_id,
        reason=f"wage_proposal_{proposal.status.lower()}:{proposal.kind}:{proposal.amount_paise}",
        now=now,
    )
    return {
        "id": str(proposal.id),
        "session_id": str(hourly.id),
        "status": proposal.status,
        "kind": proposal.kind,
        "amount_paise": proposal.amount_paise,
        "wage_adjustment_paise": hourly.wage_adjustment_paise,
    }
