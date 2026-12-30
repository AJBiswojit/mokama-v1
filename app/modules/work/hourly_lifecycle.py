"""Durable lifecycle transitions for Prompt 16 hourly work execution.

Reuses the existing bootstrap-created ``HourlySession``, ``HourlySessionEvent``,
``ArrivalCheck``, ``WageProposal``, and canonical Part M row-lock ordering
(job -> assignment -> hourly_session -> proposal). No external provider calls
happen inside database transactions.

Prompt 16 correction notes (each maps to one audit finding):

* D-1 ``computed_amount_paise`` is the immutable funding anchor written once at
  bootstrap. Clock-out never rewrites it: it records ``clock_out_at``,
  ``worked_minutes`` and the O3A ``payable_minutes`` instead.
* D-2 approval performs settlement (ESCROW release / RECORD_ONLY obligation).
* D-3 clock-in requires a funded base tranche in ESCROW mode.
* D-5 an accepted reduction caps approved minutes once; it is never also
  subtracted as money.
* D-6 approval can never exceed ``min(payable, contracted_max)`` (O7A).
* D-7 no-show refunds the base principal, records Honour, arms the employer
  decision timer and notifies both parties.
* D-8 the clock-out reminder writes a durable notification + audit row.
* D-11 every audit row uses ``hourly_session`` as its entity type.
* D-14 proposal TTL comes from the typed setting, never a hardcoded 12h.
* D-15 expiry is written by exactly one durable writer (the timer); the HTTP
  path refuses an expired proposal without mutating, so no write is lost.
* D-16 a materially positive session that rounds to zero minutes is routed to
  support review, never silently paid or forfeited.
* D-18 no local copies of policy constants.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict, Forbidden, NotFound
from app.core.uow import TransactionSession
from app.db.models.disputes import Dispute
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentRecord,
    PaymentAccount,
    PaymentCapture,
    PaymentOperation,
)
from app.db.models.trust_ops import AuditLog, OutboxEvent
from app.db.models.work import (
    ArrivalCheck,
    HourlyAdditionalWorkAuthorization,
    HourlyAttendanceCorrection,
    HourlySession,
    HourlySessionEvent,
    WageProposal,
)
from app.modules.payments.funding import admin_alert, cancel_action, order_for
from app.modules.payments.settlement import release_tranche
from app.modules.reference.settings_registry import BY_KEY
from app.modules.scheduler import service as scheduler
from app.modules.work.hourly import (
    CLOCK_IN_AUTO_CONFIRM_MINUTES,
    SessionTransitionError,
    approved_base_minutes,
    clock_in_window_opens_at,
    compute_hourly_accounting,
    elapsed_seconds,
    hourly_amount,
    payable_seconds,
    require_transition,
    round_minutes,
    round_worked_minutes,
)
from app.modules.work.repository import lock_actor_role, lock_hourly_chain
from app.modules.work.state import haversine_distance_m

_OPEN_DISPUTE_STATUSES: tuple[str, ...] = ("OPEN", "AWAITING_RESPONSE", "UNDER_REVIEW", "ESCALATED")

#: Timers cancelled once an hourly session leaves the open-attendance flow.
_HOURLY_TIMERS: tuple[str, ...] = (
    "NO_SHOW_DECLARE",
    "NO_SHOW_REMINDER",
    "SESSION_REMINDER",
    "HOURLY_CLOCK_OUT_OVERDUE",
    "APPROVAL_REMINDER_12H",
    "APPROVAL_REMINDER_22H",
    "AUTO_APPROVE",
)

#: O2A strict allowlist of structured provenance fields. Evidence is never a
#: free-text-only explanation and never nested.
_ALLOWED_PROVENANCE: frozenset[str] = frozenset(
    {
        "session_id",
        "assignment_id",
        "job_id",
        "proposal_id",
        "authorization_id",
        "tranche_id",
        "payment_mode",
        "reason_code",
        "policy_source",
        "original_minutes",
        "proposed_minutes",
        "approved_minutes",
        "approved_base_minutes",
        "approved_additional_minutes",
        "payable_minutes",
        "worked_minutes",
        "recorded_seconds",
        "funded_minutes",
        "additional_authorized_minutes",
        "additional_funded_minutes",
        "authorized_minutes",
        "outstanding_overage_minutes",
        "rate_per_hour_paise",
        "policy_floor_paise",
        "protected_worked_minutes",
        "earned_floor_paise",
        "declared_at",
        "replacement_shift_created",
        "original_wage_paise",
        "proposed_wage_paise",
        "approved_wage_paise",
        "base_release_paise",
        "additional_release_paise",
        "bonus_paise",
        "wage_adjustment_paise",
        "total_earned_paise",
        "total_paid_paise",
        "obligation_paise",
        "zero_rounded",
        "actor_kind",
        "kind",
        "status",
    }
)


class _RegistryDefaults:
    """SettingsReader fallback: typed registry defaults (P14 precedent)."""

    async def get(self, key: str) -> Any:
        return BY_KEY[key].default


def _reader(settings: Any) -> Any:
    return settings if callable(getattr(settings, "get", None)) else _RegistryDefaults()


async def _setting(settings: Any, key: str) -> Any:
    return await _reader(settings).get(key)


def _provenance(**fields: Any) -> dict[str, Any]:
    """Build a validated structured provenance dict (O2A)."""
    unknown = set(fields) - _ALLOWED_PROVENANCE
    if unknown:
        raise ValueError(f"unknown provenance field(s): {sorted(unknown)}")
    return {key: value for key, value in fields.items() if value is not None}


# ---------------------------------------------------------------------------
# Durable-write helpers (all inside the caller's transaction)
# ---------------------------------------------------------------------------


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
    evidence: dict[str, Any] | None = None,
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
            evidence=evidence,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[HourlySessionEvent.event_key])
    )
    result = await session.execute(stmt)
    return bool(result.rowcount)


async def _audit(
    session: TransactionSession,
    action: str,
    entity_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    """D-11: hourly audit rows identify ``hourly_session``, never ``work_day``."""
    session.raw.add(
        AuditLog(
            actor_type="user" if actor_id is not None else "system",
            actor_id=actor_id,
            action=action,
            entity_type="hourly_session",
            entity_id=entity_id,
            before=before,
            after=after,
        )
    )


async def _notify(
    session: TransactionSession,
    event_type: str,
    entity_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    now: dt.datetime,
    suffix: str = "",
) -> None:
    key = f"{event_type}:{entity_id}:{user_id}:{suffix or 'v1'}"
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type=event_type,
            aggregate_type="hourly_session",
            aggregate_id=entity_id,
            payload={"user_id": str(user_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )


async def _cancel_timers(
    session: TransactionSession,
    session_id: uuid.UUID,
    now: dt.datetime,
    types: tuple[str, ...],
    *,
    skip: str | None = None,
) -> None:
    """Cancel timers, never the action that is currently executing itself.

    A running action must complete through the fence/complete path: cancelling
    its own claimed row would leave ``done`` with a cancel reason and violate
    ``ck_scheduled_actions_cancelled_state_coherent``.
    """
    for action_type in types:
        if action_type == skip:
            continue
        await cancel_action(session, action_type, session_id, now)


async def _honour(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    role: str,
    event_type: str,
    scope_id: uuid.UUID,
    reason: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
    settings: Any,
    evidence: dict[str, Any],
) -> None:
    from app.modules.honour.service import apply_event

    await apply_event(
        session,
        user_id=user_id,
        role=role,
        event_type=event_type,
        scope_type="hourly_session",
        scope_id=str(scope_id),
        reason=reason,
        actor_type=actor_type,
        actor_id=actor_id,
        now=now,
        settings=_reader(settings),
        evidence=evidence,
    )


async def _has_open_financial_dispute(session: TransactionSession, session_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(Dispute.id).where(
            Dispute.scope_type == "hourly_session",
            Dispute.session_id == session_id,
            Dispute.kind == "FINANCIAL",
            Dispute.status.in_(_OPEN_DISPUTE_STATUSES),
        )
    )
    return found is not None


async def _base_tranche(
    session: TransactionSession, assignment_id: uuid.UUID, session_id: uuid.UUID
) -> EscrowTranche | None:
    return cast(
        EscrowTranche | None,
        await session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.assignment_id == assignment_id,
                EscrowTranche.session_id == session_id,
                EscrowTranche.kind == "hourly",
            )
        ),
    )


async def _tranche_by_occurrence(
    session: TransactionSession, assignment_id: uuid.UUID, occurrence: str
) -> EscrowTranche | None:
    return cast(
        EscrowTranche | None,
        await session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.assignment_id == assignment_id,
                EscrowTranche.occurrence_key == occurrence,
            )
        ),
    )


async def _authorizations(
    session: TransactionSession, session_id: uuid.UUID
) -> list[HourlyAdditionalWorkAuthorization]:
    rows = await session.execute(
        select(HourlyAdditionalWorkAuthorization)
        .where(HourlyAdditionalWorkAuthorization.session_id == session_id)
        .order_by(
            HourlyAdditionalWorkAuthorization.created_at,
            HourlyAdditionalWorkAuthorization.id,
        )
        .with_for_update()
    )
    return list(rows.scalars().all())


def _funded_authorized_minutes(rows: list[HourlyAdditionalWorkAuthorization]) -> int:
    return sum(row.authorized_minutes for row in rows if row.status in {"FUNDED", "RELEASED"})


def _accounting(
    hourly: HourlySession, authorizations: list[HourlyAdditionalWorkAuthorization]
) -> Any:
    approved_total = (
        None
        if hourly.approved_minutes is None
        else hourly.approved_minutes + (hourly.approved_additional_minutes or 0)
    )
    return compute_hourly_accounting(
        scheduled_start_at=hourly.scheduled_start_at,
        scheduled_end_at=hourly.scheduled_end_at,
        contracted_max_minutes=hourly.max_minutes,
        originally_funded_minutes=hourly.max_minutes,
        worked_minutes=hourly.worked_minutes or 0,
        rate_per_hour_paise=hourly.rate_per_hour_paise,
        clock_in_at=hourly.clock_in_at,
        clock_out_at=hourly.clock_out_at,
        additional_authorized_minutes=sum(
            row.authorized_minutes for row in authorizations if row.status != "CANCELLED"
        ),
        additional_confirmed_funded_minutes=_funded_authorized_minutes(authorizations),
        approved_minutes=approved_total,
        approved_additional_minutes=hourly.approved_additional_minutes,
    )


# ---------------------------------------------------------------------------
# Authorization / projection helpers
# ---------------------------------------------------------------------------


def _require_worker(assignment: BookingAssignment, actor_id: uuid.UUID) -> None:
    if assignment.worker_id != actor_id:
        raise Forbidden(details={"reason": "not_assignment_worker"})


def _require_employer(job: Job, actor_id: uuid.UUID) -> None:
    if job.employer_id != actor_id:
        raise Forbidden(details={"reason": "not_job_employer"})


def _require_live_assignment(assignment: BookingAssignment) -> None:
    if assignment.status not in {"booked", "in_progress"}:
        raise Conflict(
            details={"reason": "booking_not_active", "assignment_status": assignment.status}
        )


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
    from app.modules.honour.events import no_show_policy_seconds

    return no_show_policy_seconds(assignment.terms_snapshot)


def serialize_session(
    hourly: HourlySession,
    *,
    assignment: BookingAssignment,
    authorizations: list[HourlyAdditionalWorkAuthorization] | None = None,
) -> dict[str, Any]:
    """Allowlisted party-only projection of an HourlySession.

    Every binding quantity stays separately identifiable (§4): funded capacity,
    recorded attendance, O3A payable minutes, approved base and additional
    minutes, outstanding overage and the earned/paid split.
    """
    rows = authorizations or []
    accounting = _accounting(hourly, rows)
    approved_total = (hourly.approved_minutes or 0) + (hourly.approved_additional_minutes or 0)
    # O7A/§5: before approval the exposure is "payable beyond funded capacity";
    # after approval it is "payable that is neither approved nor funded". Either
    # way the unapproved/unfunded minutes remain separately identifiable.
    outstanding_minutes = (
        max(0, accounting.payable_minutes - accounting.funded_minutes)
        if hourly.approved_minutes is None
        else max(0, accounting.payable_minutes - approved_total)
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
        "payable_minutes": accounting.payable_minutes,
        "recorded_seconds": str(accounting.recorded_seconds),
        "early_arrival_seconds": str(accounting.early_arrival_seconds),
        "zero_rounded_review_required": accounting.zero_rounded_review,
        "approved_minutes": hourly.approved_minutes,
        "approved_additional_minutes": hourly.approved_additional_minutes,
        "additional_authorized_minutes": accounting.additional_authorized_minutes,
        "additional_funded_minutes": accounting.additional_confirmed_funded_minutes,
        "applicable_funded_payable_minutes": accounting.applicable_funded_payable_minutes,
        "additional_payable_minutes": accounting.additional_payable_minutes,
        "outstanding_overage_minutes": outstanding_minutes,
        "overage_beyond_funding_minutes": accounting.outstanding_overage_minutes,
        "rate_per_hour_paise": hourly.rate_per_hour_paise,
        "computed_amount_paise": hourly.computed_amount_paise,
        "wage_adjustment_paise": hourly.wage_adjustment_paise,
        "final_amount_paise": hourly.final_amount_paise,
        "base_payable_paise": accounting.base_payable_paise,
        "additional_payable_paise": accounting.additional_payable_paise,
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
    """Party-only read view; suspended workers retain read/wage access.

    D-17: a read never takes ``FOR UPDATE``; the shared lock helper is only for
    transitions, so concurrent readers cannot serialize behind each other.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id, for_update=False)
    if actor_id not in {assignment.worker_id, job.employer_id}:
        # Party-only read. A non-party learns nothing: the answer is the same as
        # for a session that does not exist (daily work-day parity, §7).
        raise NotFound()
    rows = list(
        (
            await session.execute(
                select(HourlyAdditionalWorkAuthorization)
                .where(HourlyAdditionalWorkAuthorization.session_id == session_id)
                .order_by(HourlyAdditionalWorkAuthorization.created_at)
            )
        )
        .scalars()
        .all()
    )
    view = serialize_session(hourly, assignment=assignment, authorizations=rows)
    corrections = (
        (
            await session.execute(
                select(HourlyAttendanceCorrection)
                .where(HourlyAttendanceCorrection.session_id == session_id)
                .order_by(HourlyAttendanceCorrection.created_at)
            )
        )
        .scalars()
        .all()
    )
    view["attendance_corrections"] = [
        {
            "id": str(row.id),
            "kind": row.kind,
            "status": row.status,
            "reported_event_at": (
                row.reported_event_at.isoformat() if row.reported_event_at else None
            ),
        }
        for row in corrections
    ]
    return view


# ---------------------------------------------------------------------------
# Attendance
# ---------------------------------------------------------------------------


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
        evidence=_provenance(session_id=str(hourly.id), reason_code="worker_on_the_way"),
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
    """Server-timestamped clock-in within [start-60m, no_show_cutoff).

    D-3: an ESCROW hourly session can only start once its base principal is
    funded. ``accepted_awaiting_funding`` is a prompt-12 workflow state, never
    permission to work.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    if hourly.status not in {"SCHEDULED", "ON_THE_WAY"}:
        raise Conflict(details={"reason": "already_clocked_in_or_invalid", "status": hourly.status})
    if now < clock_in_window_opens_at(hourly.scheduled_start_at):
        raise Conflict(details={"reason": "clock_in_window_not_open"})
    declare_s, _reminder_s = _snapshot_policy(assignment)
    from app.modules.honour.events import no_show_cutoff

    cutoff = no_show_cutoff(hourly.scheduled_start_at, hourly.scheduled_end_at, declare_s)
    if now >= cutoff:
        raise Conflict(details={"reason": "clock_in_after_no_show_cutoff"})
    if assignment.payment_mode == "ESCROW":
        tranche = await _base_tranche(session, assignment.id, hourly.id)
        if tranche is None or tranche.funded_at is None:
            raise Conflict(
                details={
                    "reason": "session_not_funded",
                    "assignment_status": assignment.status,
                }
            )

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

    await _cancel_timers(session, hourly.id, now, ("NO_SHOW_DECLARE",))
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
        evidence=_provenance(
            session_id=str(hourly.id),
            reason_code="worker_clocked_in",
            rate_per_hour_paise=hourly.rate_per_hour_paise,
        ),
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
        evidence=_provenance(
            session_id=str(hourly.id),
            actor_kind=actor_type,
            reason_code="clock_in_confirmed",
        ),
    )
    return serialize_session(hourly, assignment=assignment)


async def _schedule_approval_timers(
    session: TransactionSession, hourly: HourlySession, *, now: dt.datetime, settings: Any = None
) -> None:
    """Arm the 12h/22h reminders and the 24h auto-approval from the clock-out.

    The base is the persisted ``clock_out_at``, never the request time, and the
    window setting is read through the registry so no duration is duplicated
    here. Silence never pays a worker incorrectly: auto-approval runs the same
    ``approve(actor_type="system")`` machine the employer path uses.
    """
    assert hourly.clock_out_at is not None
    for action_type, run_at in (
        ("APPROVAL_REMINDER_12H", hourly.clock_out_at + dt.timedelta(hours=12)),
        ("APPROVAL_REMINDER_22H", hourly.clock_out_at + dt.timedelta(hours=22)),
    ):
        await scheduler.schedule(
            session,
            action_type=action_type,
            entity_type="work_unit",
            entity_id=hourly.id,
            run_at=run_at,
        )
    window_seconds = int(await _setting(settings, "APPROVAL_WINDOW_SECONDS"))
    await scheduler.schedule(
        session,
        action_type="AUTO_APPROVE",
        entity_type="work_unit",
        entity_id=hourly.id,
        run_at=hourly.clock_out_at + dt.timedelta(seconds=window_seconds),
    )


async def clock_out(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    """Server-timestamped clock-out.

    D-1: the funding anchor ``computed_amount_paise`` is never rewritten here.
    D-16-A: ``worked_minutes`` is persisted ROUND_HALF_UP and the O3A payable
    window starts at ``max(scheduled_start_at, clock_in_at)``; early presence is
    preserved as ``early_arrival_seconds`` evidence rather than silently paid.
    """
    _job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    if hourly.status != "CLOCKED_IN" or hourly.clock_in_at is None:
        raise Conflict(details={"reason": "clock_out_requires_clock_in", "status": hourly.status})
    try:
        worked = round_worked_minutes(hourly.clock_in_at, now)
        payable = round_minutes(payable_seconds(hourly.scheduled_start_at, hourly.clock_in_at, now))
    except ValueError as exc:
        raise Conflict(details={"reason": "invalid_clock_out_duration"}) from exc

    before = _transition(hourly, "CLOCKED_OUT")
    hourly.clock_out_at = now
    hourly.worked_minutes = worked
    hourly.payable_minutes = payable
    zero_rounded = worked == 0 and elapsed_seconds(hourly.clock_in_at, now) > 0
    if zero_rounded:
        # Never silently paid, never silently forfeited: flag for support review.
        hourly.response_overdue = True
    hourly.updated_at = now
    await _cancel_timers(
        session,
        hourly.id,
        now,
        ("NO_SHOW_DECLARE", "NO_SHOW_REMINDER", "SESSION_REMINDER", "HOURLY_CLOCK_OUT_OVERDUE"),
    )
    await _schedule_approval_timers(session, hourly, now=now, settings=settings)
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:clock_out",
        before_status=before,
        after_status="CLOCKED_OUT",
        actor_type="worker",
        actor_id=actor_id,
        reason="zero_duration_rounded_review_required" if zero_rounded else "worker_clocked_out",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            reason_code="worker_clocked_out",
            worked_minutes=worked,
            payable_minutes=payable,
            recorded_seconds=str(elapsed_seconds(hourly.clock_in_at, now)),
            zero_rounded=zero_rounded,
            funded_minutes=hourly.max_minutes,
        ),
    )
    if zero_rounded:
        await admin_alert(
            session,
            event="hourly_zero_rounded_review",
            entity_id=hourly.id,
            now=now,
            details={
                "code": "hourly_zero_rounded_review",
                "assignment_id": str(assignment.id),
                "worker_id": str(assignment.worker_id),
            },
        )
        await _audit(session, "work.hourly_zero_rounded_review", hourly.id, actor_id=actor_id)
    return serialize_session(hourly, assignment=assignment)


# ---------------------------------------------------------------------------
# Approval and settlement initiation
# ---------------------------------------------------------------------------


async def _expire_pending_proposals(
    session: TransactionSession,
    assignment: BookingAssignment,
    hourly: HourlySession,
    now: dt.datetime,
) -> None:
    rows = (
        (
            await session.execute(
                select(WageProposal)
                .where(WageProposal.session_id == hourly.id, WageProposal.status == "PENDING")
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for proposal in rows:
        proposal.status = "EXPIRED"
        proposal.updated_at = now
        await cancel_action(session, "WAGE_PROPOSAL_EXPIRE", proposal.id, now)
        for user_id in (assignment.employer_id, assignment.worker_id):
            await _notify(
                session,
                "work.wage_proposal_decided",
                proposal.id,
                user_id,
                now=now,
                suffix="expired",
            )


async def _accepted_reduction(
    session: TransactionSession, session_id: uuid.UUID
) -> WageProposal | None:
    return cast(
        WageProposal | None,
        await session.scalar(
            select(WageProposal)
            .where(
                WageProposal.session_id == session_id,
                WageProposal.kind == "reduce",
                WageProposal.status == "ACCEPTED",
            )
            .order_by(WageProposal.responded_at.desc(), WageProposal.id)
            .limit(1)
        ),
    )


async def _accepted_bonus_total(session: TransactionSession, session_id: uuid.UUID) -> int:
    rows = (
        (
            await session.execute(
                select(WageProposal.amount_paise).where(
                    WageProposal.session_id == session_id,
                    WageProposal.kind == "bonus",
                    WageProposal.status == "ACCEPTED",
                )
            )
        )
        .scalars()
        .all()
    )
    return sum(int(row) for row in rows)


async def _bonus_cap_exceeded(
    settings: Any, *, agreed_wage_paise: int, total_bonus_paise: int
) -> bool:
    pct = int(await _setting(settings, "BONUS_CAP_PCT_OF_WAGE"))
    return total_bonus_paise * 100 > agreed_wage_paise * pct


async def _ensure_session_topup(
    session: TransactionSession,
    assignment: BookingAssignment,
    hourly: HourlySession,
    *,
    occurrence: str,
    amount_paise: int,
    now: dt.datetime,
) -> tuple[EscrowTranche, dict[str, Any] | None]:
    """Create (or reuse) one occurrence-specific session top-up tranche."""
    if amount_paise <= 0:
        raise Conflict(details={"reason": "invalid_topup_amount"})
    tranche = await _tranche_by_occurrence(session, assignment.id, occurrence)
    if tranche is not None:
        if tranche.amount_paise != amount_paise:
            raise Conflict(details={"reason": "topup_identity_conflict", "occurrence": occurrence})
        return tranche, None
    account = await session.scalar(
        select(PaymentAccount).where(
            PaymentAccount.user_id == assignment.worker_id,
            PaymentAccount.provider == "mock",
        )
    )
    if account is None or account.kyc_status != "verified" or account.verified_at is None:
        raise Conflict(details={"reason": "provider_verified_payout_account_required"})
    window_seconds = int((assignment.terms_snapshot or {}).get("funding_window_seconds", 7200))
    tranche = EscrowTranche(
        assignment_id=assignment.id,
        payment_mode="ESCROW",
        work_day_id=None,
        session_id=hourly.id,
        kind="topup",
        occurrence_key=occurrence,
        amount_paise=amount_paise,
        platform_fee_paise=0,
        gateway_fee_paise=0,
        status="PENDING_FUNDING",
        funding_deadline=now + dt.timedelta(seconds=window_seconds),
        created_at=now,
        updated_at=now,
    )
    session.raw.add(tranche)
    await session.flush()
    result = await order_for(session, assignment=assignment, tranche=tranche, now=now)
    await _audit(
        session,
        "work.hourly_topup_created",
        hourly.id,
        after={"occurrence": occurrence, "amount_paise": amount_paise},
    )
    return tranche, result


async def _released_by_tranche_kind(
    session: TransactionSession, session_id: uuid.UUID
) -> dict[str, int]:
    """Released paise per tranche kind for this session (out-of-band settlements).

    §4: a cancellation after clock-out settles the earned hourly minutes and the
    remainder straight from the tranches. A later approval (manual or the
    AUTO_APPROVE timer) must record that outcome without releasing the same money
    a second time, so it reads what is already released instead of guessing.
    """
    rows = (
        await session.execute(
            select(
                EscrowTranche.kind,
                func.coalesce(func.sum(PaymentOperation.requested_amount_paise), 0),
            )
            .join(PaymentOperation, PaymentOperation.tranche_id == EscrowTranche.id)
            .where(
                EscrowTranche.session_id == session_id,
                PaymentOperation.kind == "RELEASE",
            )
            .group_by(EscrowTranche.kind)
        )
    ).all()
    return {str(kind): int(total) for kind, total in rows}


def cancellation_evidence(**fields: Any) -> dict[str, Any]:
    """O2A-validated evidence for a cancellation-compensation event (§2)."""
    return _provenance(**fields)


async def cancellation_obligation_paise(session: TransactionSession, session_id: uuid.UUID) -> int:
    """The authorized cancellation obligation recorded for one hourly session.

    Only the append-only event written inside the cancellation transition can
    authorize an obligation above the earned wage, so a caller can never assert
    a higher external due by itself.
    """
    evidence = await session.scalar(
        select(HourlySessionEvent.evidence)
        .where(
            HourlySessionEvent.session_id == session_id,
            HourlySessionEvent.reason == "employer_cancel_compensation",
        )
        .order_by(HourlySessionEvent.created_at.desc())
        .limit(1)
    )
    if not evidence:
        return 0
    return int(evidence.get("obligation_paise") or 0)


async def _held_guarantee_paise(session: TransactionSession, session_id: uuid.UUID) -> int:
    """The D-16-O guarantee preserved by an employer cancellation while CLOCKED_IN.

    The hold writes the protected guarantee as append-only evidence and leaves the
    principal reserved. Approval must consume it: protected base = max(earned, guarantee).
    """
    evidence = await session.scalar(
        select(HourlySessionEvent.evidence)
        .where(
            HourlySessionEvent.session_id == session_id,
            HourlySessionEvent.reason == "employer_cancel_compensation_hold",
        )
        .order_by(HourlySessionEvent.created_at.desc())
        .limit(1)
    )
    if not evidence:
        return 0
    return int(evidence.get("obligation_paise") or 0)


async def ensure_protected_obligation(
    session: TransactionSession,
    *,
    assignment: BookingAssignment,
    hourly: HourlySession,
    protected: int,
    now: dt.datetime,
) -> None:
    """Reconcile RECORD_ONLY obligations to the protected entitlement, once per amount.

    The primary obligation is immutable. Any excess protected entitlement (earned wages or a
    guarantee raised by an attendance finding) is carried as a cancellation supplement. The
    total of all records for the session is compared with ``protected``, so cancellation-time
    and approval-time paths never double count. The occurrence key includes the protected
    amount, so replaying the same reconciliation is a no-op.
    """
    records = list(
        (
            await session.raw.execute(
                select(ExternalPaymentRecord)
                .where(ExternalPaymentRecord.session_id == hourly.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    total_agreed = sum(int(r.agreed_due_paise) for r in records)
    if protected <= total_agreed:
        return
    key = f"hourly:{hourly.id}:employer_cancel_topup:{assignment.id}:{protected}"
    existing = await session.scalar(
        select(ExternalPaymentRecord.id).where(ExternalPaymentRecord.occurrence_key == key)
    )
    if existing is not None:
        return
    excess = protected - total_agreed
    supplement = ExternalPaymentRecord(
        assignment_id=assignment.id,
        payment_mode="RECORD_ONLY",
        work_day_id=None,
        session_id=hourly.id,
        agreed_due_paise=excess,
        confirmed_total_paise=0,
        balance_paise=excess,
        state="OUTSTANDING",
        version=1,
        kind="cancellation_supplement",
        occurrence_key=key,
    )
    session.raw.add(supplement)
    await session.flush()
    job = await session.raw.get_one(Job, assignment.job_id)
    for user_id in (assignment.worker_id, job.employer_id):
        await _notify(
            session,
            "external_payment.due",
            supplement.id,
            user_id,
            now=now,
            suffix="supplement-due",
        )


async def _release_funded_authorizations(
    session: TransactionSession,
    assignment: BookingAssignment,
    hourly: HourlySession,
    authorizations: list[HourlyAdditionalWorkAuthorization],
    *,
    approved_additional_minutes: int,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
) -> int:
    """Release exactly the approved additional minutes from funded occurrences.

    Each authorization owns its own tranche and its own stable release reason,
    so a replay (or a late capture) can never duplicate a release.
    """
    remaining = approved_additional_minutes
    released_paise = 0
    rate = hourly.rate_per_hour_paise
    for row in authorizations:
        if remaining <= 0:
            break
        if row.status != "FUNDED" or row.tranche_id is None:
            continue
        taken = min(remaining, row.authorized_minutes)
        if taken <= 0:
            continue
        portion = hourly_amount(rate, taken)
        await release_tranche(
            session,
            tranche_id=row.tranche_id,
            worker_amount=portion,
            reason=f"work-hourly-overage:{hourly.id}:{row.id}",
            actor=actor_id,
            now=now,
            refund_remainder=True,
        )
        row.status = "RELEASED"
        row.updated_at = now
        released_paise += portion
        remaining -= taken
    if remaining > 0:  # pragma: no cover - guarded before release
        raise Conflict(details={"reason": "additional_minutes_not_funded"})
    return released_paise


async def approve(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_type: str,
    now: dt.datetime,
    approved_minutes: int | None = None,
    approved_additional_minutes: int | None = None,
    bonus_paise: int = 0,
    settings: Any = None,
    running_action_type: str | None = None,
) -> dict[str, Any]:
    """Approve an hourly session and initiate settlement (never sets PAID).

    O7A bounds: ``0 <= approved_base_minutes <= min(worked, contracted_max)``.
    Additional legitimate minutes are kept in ``approved_additional_minutes``
    and are only payable when a durable, funded authorization covers them; the
    rest stays an identified outstanding obligation instead of being capped
    away or silently truncated.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if actor_type == "employer":
        if actor_id is None:
            raise Forbidden(details={"reason": "missing_actor"})
        _require_employer(job, actor_id)
        await lock_actor_role(session, actor_id, "employer")
    if hourly.status == "DISPUTED":
        raise Conflict(details={"reason": "session_disputed"})
    if hourly.status in {"APPROVED", "AUTO_APPROVED", "PAID"}:
        return serialize_session(hourly, assignment=assignment)
    if hourly.status != "CLOCKED_OUT" or hourly.worked_minutes is None:
        raise Conflict(details={"reason": "session_not_clocked_out", "status": hourly.status})
    if await _has_open_financial_dispute(session, hourly.id):
        raise Conflict(details={"reason": "session_in_dispute"})

    authorizations = await _authorizations(session, hourly.id)
    accounting = _accounting(hourly, authorizations)
    if accounting.zero_rounded_review:
        raise Conflict(details={"reason": "zero_rounded_minutes_requires_review"})

    payable = accounting.payable_minutes
    base_ceiling = approved_base_minutes(
        payable_minutes=payable, contracted_max_minutes=hourly.max_minutes
    )
    ceiling = base_ceiling
    reduction = await _accepted_reduction(session, hourly.id)
    if reduction is not None:
        proposed_minutes = await _reduction_minutes(session, reduction)
        if proposed_minutes is not None:
            ceiling = min(ceiling, proposed_minutes)

    if approved_minutes is None:
        base_approved = ceiling
    else:
        if approved_minutes < 0:
            raise Conflict(details={"reason": "invalid_approved_minutes"})
        if approved_minutes > base_ceiling:
            # D-6/O7A: approval can never exceed recorded payable work or the
            # contracted maximum, so a 60-minute session can never pay 240.
            raise Conflict(
                details={
                    "reason": "approved_minutes_exceed_work",
                    "payable_minutes": base_ceiling,
                    "requested_minutes": approved_minutes,
                }
            )
        if approved_minutes < ceiling and reduction is None:
            raise Conflict(details={"reason": "unilateral_reduction_forbidden"})
        base_approved = min(approved_minutes, ceiling)

    additional_ceiling = min(
        max(0, payable - base_approved), accounting.additional_confirmed_funded_minutes
    )
    if approved_additional_minutes is None:
        additional_approved = additional_ceiling
    else:
        if approved_additional_minutes < 0:
            raise Conflict(details={"reason": "invalid_approved_additional_minutes"})
        if approved_additional_minutes > additional_ceiling:
            raise Conflict(
                details={
                    "reason": "additional_minutes_not_funded",
                    "funded_additional_minutes": accounting.additional_confirmed_funded_minutes,
                    "requested_minutes": approved_additional_minutes,
                }
            )
        additional_approved = approved_additional_minutes

    accepted_bonus = await _accepted_bonus_total(session, hourly.id)
    total_bonus = accepted_bonus + bonus_paise
    approved_amount = hourly_amount(hourly.rate_per_hour_paise, base_approved + additional_approved)
    if total_bonus < 0 or await _bonus_cap_exceeded(
        settings, agreed_wage_paise=approved_amount, total_bonus_paise=total_bonus
    ):
        raise Conflict(details={"reason": "bonus_exceeds_cap"})

    base_tranche: EscrowTranche | None = None
    if assignment.payment_mode == "ESCROW":
        base_tranche = await _base_tranche(session, assignment.id, hourly.id)
        if base_tranche is None or base_tranche.funded_at is None:
            raise Conflict(details={"reason": "base_tranche_not_funded"})
        if base_tranche.status == "ON_HOLD_DISPUTE":
            raise Conflict(details={"reason": "session_in_dispute"})

    await _expire_pending_proposals(session, assignment, hourly, now)
    target_status = "AUTO_APPROVED" if actor_type == "system" else "APPROVED"
    before = _transition(hourly, target_status)
    hourly.approved_minutes = base_approved
    hourly.approved_additional_minutes = additional_approved
    hourly.approved_at = now
    hourly.approved_by = actor_type
    hourly.wage_adjustment_paise += total_bonus
    earned = approved_amount + hourly.wage_adjustment_paise
    hourly.final_amount_paise = earned
    outstanding_minutes = max(0, payable - base_approved - additional_approved)
    hourly.updated_at = now

    base_release = 0
    additional_release = 0
    topup_result: dict[str, Any] | None = None
    already_released = (
        await _released_by_tranche_kind(session, hourly.id)
        if assignment.payment_mode == "ESCROW"
        else {}
    )
    settled_elsewhere = False
    if assignment.payment_mode == "ESCROW":
        assert base_tranche is not None
        # D-16-O: protected base = max(earned base wage, preserved cancellation guarantee).
        # The guarantee is carved from this base tranche only, and the already-released
        # check below still prevents any amount from being paid twice.
        base_release = max(
            hourly_amount(hourly.rate_per_hour_paise, base_approved),
            await _held_guarantee_paise(session, hourly.id),
        )
        if already_released.get("hourly", 0) >= base_release and base_release > 0:
            # §4: the earned base minutes were already settled from this tranche
            # (cancellation after clock-out). Record the approval, never re-pay.
            settled_elsewhere = True
            base_release = 0
        else:
            await release_tranche(
                session,
                tranche_id=base_tranche.id,
                worker_amount=base_release,
                reason=f"work-hourly-approve:{hourly.id}",
                actor=actor_id,
                now=now,
                refund_remainder=True,
            )
        if approved_additional_minutes and already_released.get("topup", 0) >= hourly_amount(
            hourly.rate_per_hour_paise, additional_approved
        ):
            # Authorized additional minutes already released by that settlement.
            settled_elsewhere = True
            additional_release = 0
        else:
            additional_release = await _release_funded_authorizations(
                session,
                assignment,
                hourly,
                authorizations,
                approved_additional_minutes=additional_approved,
                actor_id=actor_id,
                now=now,
            )
        if total_bonus > 0:
            occurrence = f"topup:bonus:{hourly.id}"
            bonus_tranche, topup_result = await _ensure_session_topup(
                session,
                assignment,
                hourly,
                occurrence=occurrence,
                amount_paise=total_bonus,
                now=now,
            )
            if bonus_tranche.status == "FUNDED":
                await release_tranche(
                    session,
                    tranche_id=bonus_tranche.id,
                    worker_amount=bonus_tranche.amount_paise,
                    reason=f"work-hourly-bonus:{hourly.id}",
                    actor=actor_id,
                    now=now,
                    refund_remainder=False,
                )
        if base_release or additional_release:
            hourly.payment_state = "PENDING"
        elif settled_elsewhere:
            # Money moved before this approval: report the truth.
            hourly.payment_state = "SETTLED"
        else:
            # Nothing earned and nothing bonus-funded: the refund settled the
            # principal in full, so the unit closes exactly like the daily
            # zero-due path instead of waiting for a payment that is not owed.
            hourly.payment_state = "SETTLED"
            _transition(hourly, "PAID")
            await _append_event(
                session,
                hourly=hourly,
                event_key=f"hourly:{hourly.id}:paid_zero_due",
                before_status=target_status,
                after_status="PAID",
                actor_type="system",
                actor_id=None,
                reason="hourly_paid_zero_due",
                now=now,
            )
    else:  # RECORD_ONLY: approval establishes the obligation, never payment.
        if earned > 0:
            record = await session.scalar(
                select(ExternalPaymentRecord)
                .where(
                    ExternalPaymentRecord.session_id == hourly.id,
                    ExternalPaymentRecord.kind == "primary",
                )
                .with_for_update()
            )
            if record is None:
                record = ExternalPaymentRecord(
                    assignment_id=assignment.id,
                    payment_mode="RECORD_ONLY",
                    work_day_id=None,
                    session_id=hourly.id,
                    agreed_due_paise=earned,
                    confirmed_total_paise=0,
                    balance_paise=earned,
                    state="OUTSTANDING",
                    version=1,
                )
                session.raw.add(record)
                await session.flush()
            else:
                # D-16-O parity with ESCROW: protected entitlement is
                # max(earned, latest preserved guarantee). The immutable primary
                # can never shrink; any excess is carried as a supplement.
                # The cancellation obligation (RECORD_ONLY writes it as
                # employer_cancel_compensation) and any held guarantee both count.
                protected = max(
                    earned,
                    await _held_guarantee_paise(session, hourly.id),
                    await cancellation_obligation_paise(session, hourly.id),
                )
                if record.agreed_due_paise > protected:
                    raise Conflict(details={"reason": "obligation_amount_changed"})
                await ensure_protected_obligation(
                    session, assignment=assignment, hourly=hourly, protected=protected, now=now
                )
            hourly.payment_state = "DUE"
            await scheduler.schedule(
                session,
                action_type="EXTERNAL_PAYMENT_REMINDER",
                entity_type="external_payment_record",
                entity_id=record.id,
                run_at=now + dt.timedelta(hours=24),
            )
            await scheduler.schedule(
                session,
                action_type="EXTERNAL_PAYMENT_ESCALATE",
                entity_type="external_payment_record",
                entity_id=record.id,
                run_at=now + dt.timedelta(hours=72),
            )
            for user_id in (assignment.worker_id, job.employer_id):
                await _notify(
                    session, "external_payment.due", record.id, user_id, now=now, suffix="due"
                )
        else:
            hourly.payment_state = "SETTLED"
            _transition(hourly, "PAID")
            await _append_event(
                session,
                hourly=hourly,
                event_key=f"hourly:{hourly.id}:paid_zero_due",
                before_status=target_status,
                after_status="PAID",
                actor_type="system",
                actor_id=None,
                reason="hourly_paid_zero_due",
                now=now,
            )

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
        evidence=_provenance(
            session_id=str(hourly.id),
            assignment_id=str(assignment.id),
            payment_mode=assignment.payment_mode,
            reason_code=("auto_approved" if actor_type == "system" else "employer_approved"),
            actor_kind=actor_type,
            worked_minutes=hourly.worked_minutes,
            payable_minutes=payable,
            approved_base_minutes=base_approved,
            approved_additional_minutes=additional_approved,
            outstanding_overage_minutes=outstanding_minutes,
            funded_minutes=accounting.funded_minutes,
            additional_authorized_minutes=accounting.additional_authorized_minutes,
            additional_funded_minutes=accounting.additional_confirmed_funded_minutes,
            rate_per_hour_paise=hourly.rate_per_hour_paise,
            approved_wage_paise=approved_amount,
            base_release_paise=base_release,
            additional_release_paise=additional_release,
            bonus_paise=total_bonus,
            wage_adjustment_paise=hourly.wage_adjustment_paise,
            total_earned_paise=earned,
            proposal_id=str(reduction.id) if reduction is not None else None,
        ),
    )
    await _cancel_timers(session, hourly.id, now, _HOURLY_TIMERS, skip=running_action_type)
    await _audit(
        session,
        "work.hourly_approved",
        hourly.id,
        actor_id=actor_id,
        after={
            "status": hourly.status,
            "approved_base_minutes": base_approved,
            "approved_additional_minutes": additional_approved,
            "outstanding_overage_minutes": outstanding_minutes,
            "earned_paise": earned,
        },
    )
    if outstanding_minutes > 0:
        # A binding obligation is preserved and visible, never dropped.
        await admin_alert(
            session,
            event="hourly_overage_unfunded",
            entity_id=hourly.id,
            now=now,
            details={
                "code": "hourly_overage_unfunded",
                "assignment_id": str(assignment.id),
                "worker_id": str(assignment.worker_id),
                "outstanding_minutes": outstanding_minutes,
            },
        )
    if actor_type == "system":
        await _honour(
            session,
            user_id=job.employer_id,
            role="employer",
            event_type="employer_silent_review",
            scope_id=hourly.id,
            reason="employer_silent_review",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=settings,
            evidence={
                "session_id": str(hourly.id),
                "review_window_expired": True,
                "auto_approved": True,
            },
        )
    from app.modules.work.lifecycle import maybe_complete_job

    await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    view = serialize_session(hourly, assignment=assignment, authorizations=authorizations)
    if topup_result is not None:
        view["bonus_topup"] = topup_result
    return view


async def _reduction_minutes(session: TransactionSession, proposal: WageProposal) -> int | None:
    """The proposed minute ceiling recorded with a reduction proposal (O2A).

    The structured provenance lives on the immutable proposal-created event, so
    it can never be lost in free text and never has to be re-derived from the
    rounded money amount.
    """
    evidence = await session.scalar(
        select(HourlySessionEvent.evidence).where(
            HourlySessionEvent.event_key
            == f"hourly:{proposal.session_id}:proposal:{proposal.id}:created"
        )
    )
    if not isinstance(evidence, dict):
        return None
    value = evidence.get("proposed_minutes")
    return int(value) if isinstance(value, int) else None


# ---------------------------------------------------------------------------
# Absence / no-show
# ---------------------------------------------------------------------------


async def _refund_base(
    session: TransactionSession,
    assignment: BookingAssignment,
    hourly: HourlySession,
    *,
    reason: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
) -> None:
    """Refund every captured paise of the base principal (D-7)."""
    if assignment.payment_mode != "ESCROW":
        return
    tranche = await _base_tranche(session, assignment.id, hourly.id)
    if tranche is None:
        return
    if tranche.funded_at is None:
        captured = await session.scalar(
            select(func.coalesce(func.sum(PaymentCapture.actual_paise), 0)).where(
                PaymentCapture.tranche_id == tranche.id,
                PaymentCapture.disposition == "APPLIED",
            )
        )
        if not captured:
            return
    await release_tranche(
        session,
        tranche_id=tranche.id,
        worker_amount=0,
        reason=reason,
        actor=actor_id,
        now=now,
        refund_remainder=True,
    )


async def declare_no_show(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_type: str,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    """Declare NO_SHOW at/after the frozen cutoff when no clock-in occurred.

    D-7: the whole consequence set runs here — base principal refund, Honour
    fact, employer decision timer and both notification occurrences — so a
    no-show can never silently keep the worker's principal.
    """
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
    from app.modules.honour.events import no_show_cutoff

    cutoff = no_show_cutoff(hourly.scheduled_start_at, hourly.scheduled_end_at, declare_s)
    if now < cutoff:
        raise Conflict(details={"reason": "no_show_cutoff_not_reached"})
    if await _has_open_financial_dispute(session, hourly.id):
        raise Conflict(details={"reason": "session_in_dispute"})
    base_tranche: EscrowTranche | None = None
    if assignment.payment_mode == "ESCROW":
        base_tranche = await _base_tranche(session, assignment.id, hourly.id)
        if base_tranche is not None and base_tranche.status == "ON_HOLD_DISPUTE":
            raise Conflict(details={"reason": "session_in_dispute"})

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
        evidence=_provenance(
            session_id=str(hourly.id),
            assignment_id=str(assignment.id),
            payment_mode=assignment.payment_mode,
            reason_code="no_show_declared_after_cutoff",
            actor_kind=actor_type,
            funded_minutes=hourly.max_minutes,
            rate_per_hour_paise=hourly.rate_per_hour_paise,
            obligation_paise=hourly.computed_amount_paise,
        ),
    )
    await _cancel_timers(session, hourly.id, now, _HOURLY_TIMERS)
    await _refund_base(
        session,
        assignment,
        hourly,
        reason=f"hourly-no-show-refund:{hourly.id}",
        actor_id=actor_id,
        now=now,
    )
    if assignment.payment_mode == "RECORD_ONLY":
        # A declared no-show is a valid decision, not an unpaid obligation:
        # waiving keeps later settlement/external-receipt hooks from mirroring
        # money onto a unit that owes nothing.
        hourly.payment_state = "WAIVED_BY_VALID_DECISION"
    await _honour(
        session,
        user_id=assignment.worker_id,
        role="worker",
        event_type="worker_no_show",
        scope_id=hourly.id,
        reason="worker_no_show",
        actor_type="system" if actor_type != "employer" else "user",
        actor_id=actor_id,
        now=now,
        settings=settings,
        evidence={
            "session_id": str(hourly.id),
            "no_fault_exception": False,
            "arrival_recorded": False,
        },
    )
    decision_seconds = int(await _setting(settings, "NO_SHOW_EMPLOYER_DECISION_SECONDS"))
    await scheduler.schedule(
        session,
        action_type="NO_SHOW_DECISION_EXPIRE",
        entity_type="work_unit",
        entity_id=hourly.id,
        run_at=now + dt.timedelta(seconds=decision_seconds),
    )
    for user_id in (job.employer_id, assignment.worker_id):
        await _notify(session, "work.no_show_declared", hourly.id, user_id, now=now)
    await _audit(session, "work.hourly_no_show_declared", hourly.id, actor_id=actor_id)
    from app.modules.work.lifecycle import maybe_complete_job

    await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    return serialize_session(hourly, assignment=assignment)


async def clock_out_reminder(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    now: dt.datetime,
) -> dict[str, Any]:
    """Scheduled reminder at shift end when clock-out is still missing.

    Never invents a clock-out timestamp or forfeits wages. D-8: the reminder is
    a durable per-recipient notification occurrence, not a silent marker.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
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
        evidence=_provenance(session_id=str(hourly.id), reason_code="missing_clock_out_reminder"),
    )
    await _notify(session, "work.clock_out_reminder", hourly.id, assignment.worker_id, now=now)
    await _notify(
        session, "work.clock_out_reminder", hourly.id, job.employer_id, now=now, suffix="employer"
    )
    await _audit(session, "work.hourly_clock_out_reminder", hourly.id)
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
        evidence=_provenance(
            session_id=str(hourly.id), reason_code="missing_clock_out_overdue_escalation"
        ),
    )
    await _audit(session, "work.hourly_clock_out_overdue", hourly.id)
    return serialize_session(hourly, assignment=assignment)


async def resolve_no_show_decision(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    decision: str = "expire",
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    """Close the 24h employer no-show decision window for an hourly session.

    The session stays ``NO_SHOW``: nothing about attendance, fault or money is
    rewritten, no replacement shift is fabricated for a single expired hourly
    allocation (Prompt 17 owns any adjudication), and the principal refund made
    at declaration is not repeated. Only the resolution fact is recorded so the
    job outcome can be derived instead of being stranded forever.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    if hourly.status != "NO_SHOW" or hourly.no_show_declared_at is None:
        return serialize_session(hourly, assignment=assignment)
    existing = await session.scalar(
        select(HourlySessionEvent.id).where(
            HourlySessionEvent.session_id == hourly.id,
            HourlySessionEvent.event_key.like(f"hourly:{hourly.id}:no_show_decision:%"),
        )
    )
    if existing is not None:
        return serialize_session(hourly, assignment=assignment)
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:no_show_decision:{decision}",
        before_status="NO_SHOW",
        after_status="NO_SHOW",
        actor_type="system",
        actor_id=None,
        reason=f"no_show_decision_{decision}",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            assignment_id=str(assignment.id),
            payment_mode=assignment.payment_mode,
            reason_code=f"no_show_decision_{decision}",
            actor_kind="system",
            declared_at=hourly.no_show_declared_at.isoformat(),
            replacement_shift_created=False,
        ),
    )
    await _audit(session, "work.hourly_no_show_decision_expired", hourly.id)
    from app.modules.work.lifecycle import maybe_complete_job

    await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    return serialize_session(hourly, assignment=assignment)


# ---------------------------------------------------------------------------
# Wage proposals (O1A floor, O2A provenance, D-14/D-15)
# ---------------------------------------------------------------------------


async def propose_wage_adjustment(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: str,
    proposed_minutes: int | None,
    amount_paise: int,
    reason: str,
    now: dt.datetime,
    settings: Any = None,
    expires_at: dt.datetime | None = None,
) -> dict[str, Any]:
    """Create an hourly WageProposal with explicit minute-level provenance (D-16-B).

    D-14: the TTL comes from the typed ``WAGE_PROPOSAL_TTL_SECONDS`` setting.
    D-15: the durable ``WAGE_PROPOSAL_EXPIRE`` timer is the single writer of
    expiry, so a response race can never lose the EXPIRED fact.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_employer(job, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    if hourly.status != "CLOCKED_OUT" or hourly.worked_minutes is None:
        raise Conflict(details={"reason": "proposal_requires_clocked_out"})
    if await _has_open_financial_dispute(session, hourly.id):
        raise Conflict(details={"reason": "session_in_dispute"})
    existing = await session.scalar(
        select(WageProposal).where(
            WageProposal.session_id == hourly.id,
            WageProposal.status == "PENDING",
        )
    )
    if existing is not None:
        raise Conflict(details={"reason": "pending_proposal_exists"})
    authorizations = await _authorizations(session, hourly.id)
    accounting = _accounting(hourly, authorizations)
    payable = accounting.payable_minutes
    base_ceiling = approved_base_minutes(
        payable_minutes=payable, contracted_max_minutes=hourly.max_minutes
    )
    original_wage = hourly_amount(hourly.rate_per_hour_paise, base_ceiling)
    floor_paise: int | None = None
    if kind == "reduce":
        if proposed_minutes is None or not 0 <= proposed_minutes < base_ceiling:
            raise Conflict(
                details={
                    "reason": "invalid_proposed_minutes",
                    "payable_minutes": base_ceiling,
                }
            )
        proposed_wage = hourly_amount(hourly.rate_per_hour_paise, proposed_minutes)
        expected_delta = original_wage - proposed_wage
        if amount_paise != expected_delta:
            raise Conflict(
                details={
                    "reason": "proposal_amount_mismatch",
                    "expected_paise": expected_delta,
                    "received_paise": amount_paise,
                }
            )
        # O1A: a typed hourly floor, never derived from the daily floor. The
        # floor is consulted only for reductions and fails closed when unset.
        configured_floor = await _setting(settings, "WAGE_FLOOR_PER_HOUR_PAISE")
        if configured_floor is None:
            raise Conflict(details={"reason": "wage_floor_not_configured"})
        floor_paise = int(configured_floor)
        if hourly.rate_per_hour_paise < floor_paise:
            raise Conflict(
                details={
                    "reason": "reduction_below_wage_floor",
                    "rate_per_hour_paise": hourly.rate_per_hour_paise,
                    "floor_paise": floor_paise,
                }
            )
        # Part M M5 ("never reduce below applicable wage/earned obligations"):
        # the floor protects the time actually worked, so a consented reduction
        # cannot reach an amount below the floor wage for that protected time.
        # Reducing the approved minutes to zero or to a token amount is
        # therefore refused whenever a floor is configured, instead of
        # bypassing the floor that was just validated.
        protected_minutes = min(hourly.worked_minutes or 0, hourly.max_minutes)
        earned_floor_paise = hourly_amount(floor_paise, protected_minutes)
        if proposed_wage < earned_floor_paise:
            raise Conflict(
                details={
                    "reason": "reduction_below_earned_floor",
                    "protected_worked_minutes": protected_minutes,
                    "earned_floor_paise": earned_floor_paise,
                    "proposed_wage_paise": proposed_wage,
                }
            )
    else:
        accepted = await _accepted_bonus_total(session, hourly.id)
        if amount_paise <= 0:
            raise Conflict(details={"reason": "invalid_bonus_amount"})
        if await _bonus_cap_exceeded(
            settings,
            agreed_wage_paise=max(original_wage, 1),
            total_bonus_paise=accepted + amount_paise,
        ):
            raise Conflict(details={"reason": "bonus_exceeds_cap"})
    if expires_at is None:
        ttl = int(await _setting(settings, "WAGE_PROPOSAL_TTL_SECONDS"))
        expires_at = now + dt.timedelta(seconds=ttl)
    proposal = WageProposal(
        id=uuid.uuid4(),
        assignment_id=hourly.assignment_id,
        work_day_id=None,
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
    await session.flush()
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:proposal:{proposal.id}:created",
        before_status=hourly.status,
        after_status=hourly.status,
        actor_type="employer",
        actor_id=actor_id,
        reason=f"wage_proposal:{kind}",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            assignment_id=str(assignment.id),
            proposal_id=str(proposal.id),
            kind=kind,
            reason_code=f"wage_proposal_{kind}",
            original_minutes=base_ceiling,
            proposed_minutes=proposed_minutes,
            payable_minutes=payable,
            worked_minutes=hourly.worked_minutes,
            rate_per_hour_paise=hourly.rate_per_hour_paise,
            original_wage_paise=original_wage,
            proposed_wage_paise=(
                hourly_amount(hourly.rate_per_hour_paise, proposed_minutes)
                if proposed_minutes is not None
                else None
            ),
            policy_floor_paise=floor_paise,
            protected_worked_minutes=(
                min(hourly.worked_minutes or 0, hourly.max_minutes)
                if floor_paise is not None
                else None
            ),
            earned_floor_paise=(
                hourly_amount(floor_paise, min(hourly.worked_minutes or 0, hourly.max_minutes))
                if floor_paise is not None
                else None
            ),
            policy_source="WAGE_FLOOR_PER_HOUR_PAISE" if floor_paise is not None else None,
        ),
    )
    await scheduler.schedule(
        session,
        action_type="WAGE_PROPOSAL_EXPIRE",
        entity_type="wage_proposal",
        entity_id=proposal.id,
        run_at=expires_at,
    )
    await _notify(
        session, "work.wage_proposal_received", proposal.id, assignment.worker_id, now=now
    )
    await _audit(
        session,
        "work.hourly_wage_proposal_created",
        hourly.id,
        actor_id=actor_id,
        after={"proposal_id": str(proposal.id), "kind": kind, "amount_paise": amount_paise},
    )
    return {
        "id": str(proposal.id),
        "session_id": str(hourly.id),
        "assignment_id": str(assignment.id),
        "kind": proposal.kind,
        "recorded_minutes": payable,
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
    settings: Any = None,
) -> dict[str, Any]:
    """Worker explicitly accepts or rejects an hourly WageProposal.

    D-5: accepting a reduction only records the minute ceiling that approval
    later honours; the money is computed once, from minutes, at approval.
    D-15: an expired proposal is refused *before* any write, so the durable
    timer remains the one writer of the EXPIRED transition.
    """
    peek = (
        await session.execute(select(WageProposal.session_id).where(WageProposal.id == proposal_id))
    ).one_or_none()
    if peek is None or peek.session_id is None:
        raise Conflict(details={"reason": "not_hourly_proposal"})
    _job, assignment, hourly = await lock_hourly_chain(session, peek.session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    proposal = await session.scalar(
        select(WageProposal).where(WageProposal.id == proposal_id).with_for_update()
    )
    if proposal is None or proposal.status != "PENDING":
        raise Conflict(details={"reason": "proposal_not_pending"})
    if proposal.expires_at is not None and now >= proposal.expires_at:
        raise Conflict(details={"reason": "proposal_expired"})

    proposal.status = "ACCEPTED" if accept else "REJECTED"
    proposal.responded_at = now
    proposal.responded_by = actor_id
    proposal.updated_at = now
    await cancel_action(session, "WAGE_PROPOSAL_EXPIRE", proposal.id, now)
    # D-16-K: acceptance records the decision only. ``approve`` is the single
    # writer of ``wage_adjustment_paise`` (it sums the accepted bonuses), so
    # adding the amount here too would pay every accepted bonus twice.
    hourly.updated_at = now
    accounting = _accounting(hourly, await _authorizations(session, hourly.id))
    base_ceiling = approved_base_minutes(
        payable_minutes=accounting.payable_minutes, contracted_max_minutes=hourly.max_minutes
    )
    proposed_minutes = (
        await _reduction_minutes(session, proposal) if proposal.kind == "reduce" else None
    )
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:proposal:{proposal.id}:{proposal.status.lower()}",
        before_status=hourly.status,
        after_status=hourly.status,
        actor_type="worker",
        actor_id=actor_id,
        reason=f"wage_proposal_{proposal.status.lower()}",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            proposal_id=str(proposal.id),
            kind=proposal.kind,
            status=proposal.status,
            reason_code=f"wage_proposal_{proposal.status.lower()}",
            original_minutes=base_ceiling,
            proposed_minutes=proposed_minutes,
            payable_minutes=accounting.payable_minutes,
            worked_minutes=hourly.worked_minutes,
            rate_per_hour_paise=hourly.rate_per_hour_paise,
            original_wage_paise=hourly_amount(hourly.rate_per_hour_paise, base_ceiling),
            proposed_wage_paise=(
                hourly_amount(hourly.rate_per_hour_paise, proposed_minutes)
                if proposed_minutes is not None
                else None
            ),
            wage_adjustment_paise=hourly.wage_adjustment_paise,
        ),
    )
    await _notify(
        session,
        "work.wage_proposal_decided",
        proposal.id,
        assignment.employer_id,
        now=now,
        suffix=proposal.status.lower(),
    )
    await _audit(
        session,
        f"work.hourly_wage_proposal_{proposal.status.lower()}",
        hourly.id,
        actor_id=actor_id,
        after={"proposal_id": str(proposal.id), "kind": proposal.kind},
    )
    return {
        "id": str(proposal.id),
        "session_id": str(hourly.id),
        "status": proposal.status,
        "kind": proposal.kind,
        "amount_paise": proposal.amount_paise,
        "wage_adjustment_paise": hourly.wage_adjustment_paise,
    }


# ---------------------------------------------------------------------------
# Additional hours (O6 / §5): durable occurrence-specific authorization
# ---------------------------------------------------------------------------


async def authorize_additional_work(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    authorized_minutes: int,
    reason: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Employer authorizes extra minutes for one specific session occurrence.

    Identity is ``topup:overage:{session_id}:{authorization_id}``: a static
    per-session key would let a second increment silently reuse the first
    tranche's money.
    """
    job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_employer(job, actor_id)
    await lock_actor_role(session, actor_id, "employer")
    if authorized_minutes <= 0:
        raise Conflict(details={"reason": "invalid_authorized_minutes"})
    if hourly.status not in {"SCHEDULED", "ON_THE_WAY", "CLOCKED_IN", "CLOCKED_OUT"}:
        raise Conflict(details={"reason": "session_not_authorizable", "status": hourly.status})
    if assignment.payment_mode != "ESCROW":
        raise Conflict(details={"reason": "escrow_mode_required_for_additional_hours"})
    authorization = HourlyAdditionalWorkAuthorization(
        assignment_id=assignment.id,
        session_id=hourly.id,
        authorized_minutes=authorized_minutes,
        rate_per_hour_paise=hourly.rate_per_hour_paise,
        authorized_by=actor_id,
        status="PENDING_FUNDING",
        reason=reason,
        created_at=now,
        updated_at=now,
    )
    session.raw.add(authorization)
    await session.flush()
    occurrence = f"topup:overage:{hourly.id}:{authorization.id}"
    amount = hourly_amount(hourly.rate_per_hour_paise, authorized_minutes)
    tranche, order_result = await _ensure_session_topup(
        session,
        assignment,
        hourly,
        occurrence=occurrence,
        amount_paise=amount,
        now=now,
    )
    authorization.tranche_id = tranche.id
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:additional:{authorization.id}:authorized",
        before_status=hourly.status,
        after_status=hourly.status,
        actor_type="employer",
        actor_id=actor_id,
        reason="additional_hours_authorized",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            assignment_id=str(assignment.id),
            authorization_id=str(authorization.id),
            tranche_id=str(tranche.id),
            reason_code="additional_hours_authorized",
            authorized_minutes=authorized_minutes,
            rate_per_hour_paise=hourly.rate_per_hour_paise,
            obligation_paise=amount,
            status=tranche.status,
        ),
    )
    await _audit(
        session,
        "work.hourly_additional_authorized",
        hourly.id,
        actor_id=actor_id,
        after={
            "authorization_id": str(authorization.id),
            "authorized_minutes": authorized_minutes,
            "amount_paise": amount,
        },
    )
    result: dict[str, Any] = {
        "authorization_id": str(authorization.id),
        "session_id": str(hourly.id),
        "authorized_minutes": authorized_minutes,
        "amount_paise": amount,
        "status": authorization.status,
        "funding": order_result,
    }
    return result


# ---------------------------------------------------------------------------
# Worker attendance correction (O4A): reported, never rewritten
# ---------------------------------------------------------------------------


async def report_attendance_correction(
    session: TransactionSession,
    *,
    session_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: str,
    reported_event_at: dt.datetime | None,
    evidence: dict[str, Any],
    now: dt.datetime,
) -> dict[str, Any]:
    """Record a worker-reported clock-in/clock-out correction for support review.

    The authoritative timestamp is never mutated here (O4A): a correction is an
    append-only report with its own durable row and immutable evidence, and
    contested adjudication belongs to Prompt 17.
    """
    _job, assignment, hourly = await lock_hourly_chain(session, session_id)
    _require_worker(assignment, actor_id)
    await lock_actor_role(session, actor_id, "worker")
    if kind not in {"CLOCK_IN", "CLOCK_OUT"}:
        raise Conflict(details={"reason": "invalid_correction_kind"})
    pending = await session.scalar(
        select(HourlyAttendanceCorrection.id).where(
            HourlyAttendanceCorrection.session_id == hourly.id,
            HourlyAttendanceCorrection.kind == kind,
            HourlyAttendanceCorrection.status == "PENDING",
        )
    )
    if pending is not None:
        raise Conflict(details={"reason": "correction_already_pending"})
    if hourly.status in {"NO_SHOW", "PAID"} and kind == "CLOCK_OUT":
        raise Conflict(details={"reason": "correction_not_applicable", "status": hourly.status})
    unknown = set(evidence) - _ALLOWED_PROVENANCE
    if unknown:
        raise Conflict(details={"reason": "invalid_evidence", "unknown": sorted(unknown)})
    correction = HourlyAttendanceCorrection(
        assignment_id=assignment.id,
        session_id=hourly.id,
        reported_by=actor_id,
        kind=kind,
        reported_event_at=reported_event_at,
        evidence={**evidence, "session_id": str(hourly.id), "kind": kind},
        status="PENDING",
        created_at=now,
        updated_at=now,
    )
    session.raw.add(correction)
    await session.flush()
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:correction:{correction.id}:reported",
        before_status=hourly.status,
        after_status=hourly.status,
        actor_type="worker",
        actor_id=actor_id,
        reason="attendance_correction_reported",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            assignment_id=str(assignment.id),
            kind=kind,
            reason_code="attendance_correction_reported",
            status="PENDING",
        ),
    )
    await admin_alert(
        session,
        event="hourly_attendance_correction_reported",
        entity_id=correction.id,
        now=now,
        details={
            "code": "hourly_attendance_correction_reported",
            "session_id": str(hourly.id),
            "worker_id": str(assignment.worker_id),
            "kind": kind,
        },
    )
    await _audit(
        session,
        "work.hourly_attendance_correction_reported",
        hourly.id,
        actor_id=actor_id,
        after={"correction_id": str(correction.id), "kind": kind},
    )
    return {
        "id": str(correction.id),
        "session_id": str(hourly.id),
        "kind": kind,
        "status": correction.status,
        "reported_event_at": (
            correction.reported_event_at.isoformat() if correction.reported_event_at else None
        ),
    }


# ---------------------------------------------------------------------------
# Financial capture / confirmation hooks (§5)
# ---------------------------------------------------------------------------


async def on_hourly_topup_funded(
    session: TransactionSession, tranche: EscrowTranche, *, now: dt.datetime
) -> None:
    """Capture hook for a funded hourly top-up (bonus or authorized overage).

    A late capture must release exactly the occurrence's own principal — never a
    duplicate of an earlier release, and never the undisputed base wage.
    """
    if tranche.session_id is None or tranche.status != "FUNDED":
        return
    hourly = await session.scalar(
        select(HourlySession)
        .where(HourlySession.id == tranche.session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if hourly is None:
        return
    occurrence = tranche.occurrence_key or ""
    if occurrence.startswith("topup:overage:"):
        authorization = await session.scalar(
            select(HourlyAdditionalWorkAuthorization)
            .where(HourlyAdditionalWorkAuthorization.tranche_id == tranche.id)
            .with_for_update()
        )
        if authorization is None:
            return
        if authorization.status == "PENDING_FUNDING":
            # The funded fact is recorded as soon as the principal is captured,
            # whether or not the session has been approved yet: an overage
            # funded while work is still in progress must already count as
            # funded capacity at approval, otherwise the earned minutes would be
            # misreported as outstanding and the captured principal stranded.
            authorization.status = "FUNDED"
            authorization.updated_at = now
            await _append_event(
                session,
                hourly=hourly,
                event_key=f"hourly:{hourly.id}:additional:{authorization.id}:funded",
                before_status=hourly.status,
                after_status=hourly.status,
                actor_type="system",
                actor_id=None,
                reason="additional_hours_funded",
                now=now,
                evidence=_provenance(
                    session_id=str(hourly.id),
                    authorization_id=str(authorization.id),
                    tranche_id=str(tranche.id),
                    reason_code="additional_hours_funded",
                    authorized_minutes=authorization.authorized_minutes,
                    rate_per_hour_paise=authorization.rate_per_hour_paise,
                ),
            )
        if authorization.status != "FUNDED":
            return
        if hourly.status not in {"APPROVED", "AUTO_APPROVED", "PAID"}:
            # Approval releases it from the funded occurrence.
            return
        payable = hourly.payable_minutes or 0
        already_approved = (hourly.approved_minutes or 0) + (
            hourly.approved_additional_minutes or 0
        )
        available = min(
            max(0, payable - already_approved),
            authorization.authorized_minutes,
        )
        if available <= 0:
            return
        portion = hourly_amount(hourly.rate_per_hour_paise, available)
        await release_tranche(
            session,
            tranche_id=tranche.id,
            worker_amount=portion,
            reason=f"work-hourly-overage:{hourly.id}:{authorization.id}",
            actor=None,
            now=now,
            refund_remainder=True,
        )
        authorization.status = "RELEASED"
        hourly.approved_additional_minutes = (hourly.approved_additional_minutes or 0) + available
        hourly.final_amount_paise += portion
        hourly.payment_state = (
            "PENDING" if hourly.payment_state not in {"SETTLED"} else "PARTIALLY_PAID"
        )
        hourly.updated_at = now
        await _append_event(
            session,
            hourly=hourly,
            event_key=f"hourly:{hourly.id}:additional:{authorization.id}:released",
            before_status=hourly.status,
            after_status=hourly.status,
            actor_type="system",
            actor_id=None,
            reason="additional_hours_funded_and_released",
            now=now,
            evidence=_provenance(
                session_id=str(hourly.id),
                authorization_id=str(authorization.id),
                tranche_id=str(tranche.id),
                reason_code="additional_hours_funded_and_released",
                approved_additional_minutes=hourly.approved_additional_minutes,
                additional_release_paise=portion,
                total_earned_paise=hourly.final_amount_paise,
            ),
        )
        await _audit(
            session,
            "work.hourly_additional_released",
            hourly.id,
            after={"authorization_id": str(authorization.id), "released_paise": portion},
        )
        return
    if occurrence.startswith("topup:bonus:"):
        if hourly.status not in {"APPROVED", "AUTO_APPROVED", "PAID"}:
            return
        await release_tranche(
            session,
            tranche_id=tranche.id,
            worker_amount=tranche.amount_paise,
            reason=f"work-hourly-bonus:{hourly.id}",
            actor=None,
            now=now,
            refund_remainder=False,
        )
        await _append_event(
            session,
            hourly=hourly,
            event_key=f"hourly:{hourly.id}:bonus:{tranche.id}:released",
            before_status=hourly.status,
            after_status=hourly.status,
            actor_type="system",
            actor_id=None,
            reason="bonus_topup_funded_and_released",
            now=now,
            evidence=_provenance(
                session_id=str(hourly.id),
                tranche_id=str(tranche.id),
                reason_code="bonus_topup_funded_and_released",
                bonus_paise=tranche.amount_paise,
            ),
        )


async def on_hourly_settled(
    session: TransactionSession,
    hourly: HourlySession,
    *,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """Provider-confirmed settlement hook: the only path to hourly ``PAID``."""
    if hourly.status not in {"APPROVED", "AUTO_APPROVED"}:
        return
    before = _transition(hourly, "PAID")
    hourly.updated_at = now
    await _append_event(
        session,
        hourly=hourly,
        event_key=f"hourly:{hourly.id}:paid",
        before_status=before,
        after_status="PAID",
        actor_type="system",
        actor_id=None,
        reason="provider_confirmed_payment",
        now=now,
        evidence=_provenance(
            session_id=str(hourly.id),
            reason_code="provider_confirmed_payment",
            total_earned_paise=hourly.final_amount_paise,
            payment_mode="ESCROW",
        ),
    )
    await _audit(
        session,
        "work.hourly_paid",
        hourly.id,
        after={"status": "PAID", "total_earned_paise": hourly.final_amount_paise},
    )
    # Prompt 16 item 7: the job outcome (and its once-only paid-work Honour) is
    # derived from actually confirmed payment, never from an approval alone.
    job = await session.scalar(select(Job).where(Job.id == hourly.job_id))
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == hourly.assignment_id)
    )
    if job is not None and assignment is not None:
        from app.modules.work.lifecycle import maybe_complete_job

        await maybe_complete_job(session, job, assignment, now=now, settings=settings)


async def on_hourly_external_settled(
    session: TransactionSession,
    assignment: BookingAssignment,
    hourly: HourlySession,
    *,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """Counterparty-confirmed RECORD_ONLY receipt: hourly ``PAID`` (no ESCROW)."""
    if assignment.payment_mode != "RECORD_ONLY":
        return
    await on_hourly_settled(session, hourly, now=now, settings=settings)


__all__ = [
    "approve",
    "authorize_additional_work",
    "cancellation_evidence",
    "cancellation_obligation_paise",
    "clock_in",
    "clock_out",
    "clock_out_overdue",
    "clock_out_reminder",
    "confirm_clock_in",
    "declare_no_show",
    "hourly_session_view",
    "on_hourly_external_settled",
    "on_hourly_settled",
    "on_hourly_topup_funded",
    "on_the_way",
    "propose_wage_adjustment",
    "report_attendance_correction",
    "respond_wage_proposal",
    "serialize_session",
]
