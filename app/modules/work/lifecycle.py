"""Prompt 15 daily work-execution transitions (Part E4/E9, Part M M4/M5).

Every transition here assumes the caller already holds the canonical locks
(job → assignment → work unit → tranche …) and has authorized the actor;
both the HTTP service (:mod:`app.modules.work.service`) and the scheduler
handlers (:mod:`app.modules.work.handlers`) funnel through these functions
so a timer and an endpoint can never implement two different machines.

Money moves only through the Prompt 14 settlement verbs
(:func:`app.modules.payments.settlement.release_tranche` /
:func:`app.modules.payments.funding.order_for`); this module never writes
ledger rows, captures or operations directly. ``PAID`` is set only from
provider/external confirmation hooks (:func:`on_unit_payment_settled`,
:func:`on_external_settled`), never from an approval.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict
from app.core.uow import TransactionSession
from app.db.models.disputes import Dispute
from app.db.models.jobs import BookingAssignment, BookingReservation, Job, JobStatusEvent
from app.db.models.payments import EscrowTranche, ExternalPaymentRecord, PaymentAccount
from app.db.models.trust_ops import AuditLog, OutboxEvent
from app.db.models.work import (
    ArrivalCheck,
    HourlySession,
    HourlySessionEvent,
    WageProposal,
    WorkDay,
    WorkDayEvent,
    WorkFinishRequest,
)
from app.modules.honour.events import no_show_cutoff as _shared_no_show_cutoff
from app.modules.honour.events import (
    no_show_policy_seconds,
    no_show_reminder_at,
)
from app.modules.jobs.state import JobActorKind, Transition, edge_for, occurrence_key
from app.modules.payments.funding import cancel_action, order_for
from app.modules.payments.settlement import release_tranche
from app.modules.reference.settings_registry import BY_KEY
from app.modules.requests.state import assignment_transition_for
from app.modules.scheduler import service as scheduler
from app.modules.work.hourly import CLOCK_OUT_OVERDUE_HOURS, TERMINAL_SESSION_STATES
from app.modules.work.state import (
    PRE_FINISH_DAY_STATES,
    TERMINAL_DAY_STATES,
    arrival_window_opens_at,
    due_paise,
    finish_window_opens_at,
    haversine_distance_m,
)

#: Re-exported frozen cutoff (single calculation, shared with Honour).
no_show_cutoff = _shared_no_show_cutoff

_OPEN_DISPUTE_STATUSES: tuple[str, ...] = ("OPEN", "AWAITING_RESPONSE", "UNDER_REVIEW", "ESCALATED")

#: Day timers cancelled when a day leaves the attendance flow early.
_DAY_TIMERS: tuple[str, ...] = (
    "ARRIVAL_AUTO_CONFIRM",
    "NO_SHOW_REMINDER",
    "NO_SHOW_DECLARE",
    "APPROVAL_REMINDER_12H",
    "APPROVAL_REMINDER_22H",
    "AUTO_APPROVE",
    "WORK_FINISH_REMINDER",
    "WORK_COMPLETION_OVERDUE",
    "NO_SHOW_DECISION_EXPIRE",
)


class _RegistryDefaults:
    """SettingsReader fallback: typed registry defaults (P14 precedent)."""

    async def get(self, key: str) -> Any:
        return BY_KEY[key].default


def _reader(settings: Any) -> Any:
    return settings if callable(getattr(settings, "get", None)) else _RegistryDefaults()


async def _setting(settings: Any, key: str) -> Any:
    return await _reader(settings).get(key)


# ---------------------------------------------------------------------------
# Small durable-write helpers (all inside the caller's transaction)
# ---------------------------------------------------------------------------


async def _event(
    session: TransactionSession,
    day: WorkDay,
    *,
    before: str | None,
    after: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    reason: str,
    event_key: str,
    now: dt.datetime,
) -> None:
    session.raw.add(
        WorkDayEvent(
            work_day_id=day.id,
            assignment_id=day.assignment_id,
            event_key=event_key,
            before_status=before,
            after_status=after,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
            created_at=now,
        )
    )


async def _audit(
    session: TransactionSession,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    session.raw.add(
        AuditLog(
            actor_type="user" if actor_id is not None else "system",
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
    entity_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    now: dt.datetime,
    suffix: str = "",
    aggregate_type: str = "work_day",
    payload: dict[str, Any] | None = None,
) -> None:
    key = f"{event_type}:{entity_id}:{user_id}:{suffix or 'v1'}"
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=entity_id,
            payload=payload or {"user_id": str(user_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )


async def _cancel_timers(
    session: TransactionSession,
    day_id: uuid.UUID,
    now: dt.datetime,
    types: tuple[str, ...],
    *,
    skip: str | None = None,
) -> None:
    """Cancel timers for one work unit, never the action executing right now.

    D-16-I: a transition must not cancel its own claimed action. The action is
    completed through the scheduler's fence/complete path, and cancelling it
    first would leave ``done`` with a cancel reason.
    """
    for action_type in types:
        if skip is not None and action_type == skip:
            continue
        await cancel_action(session, action_type, day_id, now)


async def _honour(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    role: str,
    event_type: str,
    scope_type: str,
    scope_id: str,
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
        scope_type=scope_type,
        scope_id=scope_id,
        reason=reason,
        actor_type=actor_type,
        actor_id=actor_id,
        now=now,
        settings=_reader(settings),
        evidence=evidence,
    )


async def _base_tranche(
    session: TransactionSession, assignment_id: uuid.UUID, day_id: uuid.UUID
) -> EscrowTranche | None:
    return cast(
        EscrowTranche | None,
        await session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.assignment_id == assignment_id,
                EscrowTranche.work_day_id == day_id,
                EscrowTranche.kind == "day",
            )
        ),
    )


async def _has_open_financial_dispute(session: TransactionSession, day_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(Dispute.id).where(
            Dispute.scope_type == "work_day",
            Dispute.work_day_id == day_id,
            Dispute.kind == "FINANCIAL",
            Dispute.status.in_(_OPEN_DISPUTE_STATUSES),
        )
    )
    return found is not None


async def _accepted_bonus_total(session: TransactionSession, day_id: uuid.UUID) -> int:
    rows = (
        (
            await session.execute(
                select(WageProposal.amount_paise).where(
                    WageProposal.work_day_id == day_id,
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


def _require_live_assignment(assignment: BookingAssignment) -> None:
    if assignment.status not in {"booked", "in_progress"}:
        raise Conflict(
            details={"reason": "booking_not_active", "assignment_status": assignment.status}
        )


def _booking_no_show_policy(assignment: BookingAssignment) -> tuple[int, int]:
    """The immutable snapshot no-show offsets for one booking.

    The single resolution point every cutoff/reminder computation in this
    module uses: snapshot values from offer time, deterministic 4h/2h
    defaults for historical snapshots that predate the fields. Live
    settings are never consulted for no-show timing.
    """
    return no_show_policy_seconds(assignment.terms_snapshot)


# ---------------------------------------------------------------------------
# Activation timers (booked assignments only)
# ---------------------------------------------------------------------------


async def schedule_activation(
    session: TransactionSession,
    assignment: BookingAssignment,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """Schedule the per-day attendance timers for a freshly booked assignment.

    Called exactly once per activation (ESCROW capture completing the booking
    predicate, or RECORD_ONLY acceptance). Scheduling is idempotent by the
    scheduler's durable logical keys, so a replay cannot duplicate timers.
    """
    declare_seconds, reminder_seconds = _booking_no_show_policy(assignment)
    escalation_seconds = int(await _setting(settings, "WORK_COMPLETION_ESCALATION_SECONDS"))
    days = (
        (
            await session.execute(
                select(WorkDay)
                .where(WorkDay.assignment_id == assignment.id)
                .order_by(WorkDay.work_date)
            )
        )
        .scalars()
        .all()
    )
    for day in days:
        if day.status != "SCHEDULED":
            continue
        cutoff = no_show_cutoff(day.scheduled_start_at, day.scheduled_end_at, declare_seconds)
        reminder_at = no_show_reminder_at(day.scheduled_start_at, cutoff, reminder_seconds)
        if reminder_at > now:
            await scheduler.schedule(
                session,
                action_type="NO_SHOW_REMINDER",
                entity_type="work_unit",
                entity_id=day.id,
                run_at=reminder_at,
            )
        await scheduler.schedule(
            session,
            action_type="NO_SHOW_DECLARE",
            entity_type="work_unit",
            entity_id=day.id,
            run_at=cutoff,
        )
        await scheduler.schedule(
            session,
            action_type="WORK_FINISH_REMINDER",
            entity_type="work_unit",
            entity_id=day.id,
            run_at=day.scheduled_end_at,
        )
        await scheduler.schedule(
            session,
            action_type="WORK_COMPLETION_OVERDUE",
            entity_type="work_unit",
            entity_id=day.id,
            run_at=day.scheduled_end_at + dt.timedelta(seconds=escalation_seconds),
        )
    await _schedule_hourly_activation(
        session,
        assignment,
        now=now,
        declare_seconds=declare_seconds,
        reminder_seconds=reminder_seconds,
    )


async def _schedule_hourly_activation(
    session: TransactionSession,
    assignment: BookingAssignment,
    *,
    now: dt.datetime,
    declare_seconds: int,
    reminder_seconds: int = 0,
) -> None:
    """Prompt 16 D-10/O5': make the hourly timers actually reachable.

    Without this, the hourly reminder/overdue/no-show handlers exist but nothing
    ever schedules them. Three canonical action types are used:

    * ``NO_SHOW_DECLARE`` (``work_unit``) — an hourly session is a work unit, so
      the same canonical timer declares its no-show at the frozen cutoff.
    * ``SESSION_REMINDER`` (``hourly_session``) — the *only* clock-out reminder
      (owner decision O5'); the deprecated ``HOURLY_CLOCK_OUT_REMINDER`` alias is
      never scheduled.
    * ``HOURLY_CLOCK_OUT_OVERDUE`` (``hourly_session``) — 24h escalation.
    """
    sessions = (
        (
            await session.execute(
                select(HourlySession)
                .where(HourlySession.assignment_id == assignment.id)
                .order_by(HourlySession.scheduled_start_at)
            )
        )
        .scalars()
        .all()
    )
    for hourly in sessions:
        if hourly.status != "SCHEDULED":
            continue
        cutoff = no_show_cutoff(hourly.scheduled_start_at, hourly.scheduled_end_at, declare_seconds)
        # §7: the Part M "shift start + 2h" reminder applies to an hourly session
        # exactly as it does to a daily work day — an hourly session is a work
        # unit. Without this the handler exists but nothing ever arms it.
        reminder_at = no_show_reminder_at(hourly.scheduled_start_at, cutoff, reminder_seconds)
        if reminder_at > now:
            await scheduler.schedule(
                session,
                action_type="NO_SHOW_REMINDER",
                entity_type="work_unit",
                entity_id=hourly.id,
                run_at=reminder_at,
            )
        await scheduler.schedule(
            session,
            action_type="NO_SHOW_DECLARE",
            entity_type="work_unit",
            entity_id=hourly.id,
            run_at=cutoff,
        )
        await scheduler.schedule(
            session,
            action_type="SESSION_REMINDER",
            entity_type="hourly_session",
            entity_id=hourly.id,
            run_at=max(hourly.scheduled_end_at, now),
        )
        await scheduler.schedule(
            session,
            action_type="HOURLY_CLOCK_OUT_OVERDUE",
            entity_type="hourly_session",
            entity_id=hourly.id,
            run_at=hourly.scheduled_end_at + dt.timedelta(hours=CLOCK_OUT_OVERDUE_HOURS),
        )


# ---------------------------------------------------------------------------
# Arrival / finish
# ---------------------------------------------------------------------------


async def _maybe_start_booking(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    *,
    actor_kind: JobActorKind,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> None:
    """First recorded arrival moves assignment + job BOOKED -> IN_PROGRESS once."""
    if assignment.status == "booked":
        assignment_transition_for("booked", "in_progress")
        assignment.status = "in_progress"
        assignment.updated_at = now
    if job.status == "BOOKED":
        edge = edge_for(Transition.WORK_START, job.status)
        previous = job.status
        job.status = edge.to_status
        job.version = int(job.version) + 1
        job.updated_at = now
        session.raw.add(
            JobStatusEvent(
                job_id=job.id,
                from_status=previous,
                to_status=edge.to_status,
                actor_type=actor_kind.value,
                actor_id=actor_id,
                reason="work.started",
                occurrence_key=occurrence_key(Transition.WORK_START, job.id, str(assignment.id)),
                created_at=now,
            )
        )


async def record_arrival(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> WorkDay:
    """Worker arrival tap. Never blocked by a missing location fix (M5/M7)."""
    _require_live_assignment(assignment)
    if day.status != "SCHEDULED":
        raise Conflict(details={"reason": "day_not_scheduled", "status": day.status})
    if now < arrival_window_opens_at(day.scheduled_start_at):
        raise Conflict(details={"reason": "arrival_window_not_open"})
    if now >= day.scheduled_end_at:
        raise Conflict(details={"reason": "arrival_window_closed"})
    if assignment.payment_mode == "ESCROW":
        tranche = await _base_tranche(session, assignment.id, day.id)
        if tranche is None or tranche.funded_at is None:
            raise Conflict(details={"reason": "shift_not_funded"})
    if (
        bool(await _setting(settings, "LOCATION_CHECK_ENABLED"))
        and latitude is not None
        and longitude is not None
        and job.site_latitude is not None
        and job.site_longitude is not None
    ):
        radius = int(await _setting(settings, "LOCATION_CHECK_RADIUS_M"))
        distance_m = haversine_distance_m(
            latitude, longitude, job.site_latitude, job.site_longitude
        )
        session.raw.add(
            ArrivalCheck(
                assignment_id=assignment.id,
                work_day_id=day.id,
                distance_m=distance_m,
                within_radius=distance_m <= radius,
                captured_at=now,
            )
        )
    previous = day.status
    day.status = "WORKER_ARRIVED"
    day.worker_arrived_at = now
    day.updated_at = now
    await _event(
        session,
        day,
        before=previous,
        after="WORKER_ARRIVED",
        actor_type="worker",
        actor_id=actor_id,
        reason="work.arrived",
        event_key=f"arrive:{day.id}",
        now=now,
    )
    await _cancel_timers(session, day.id, now, ("NO_SHOW_REMINDER", "NO_SHOW_DECLARE"))
    await scheduler.schedule(
        session,
        action_type="ARRIVAL_AUTO_CONFIRM",
        entity_type="work_unit",
        entity_id=day.id,
        run_at=now
        + dt.timedelta(seconds=int(await _setting(settings, "ARRIVAL_AUTO_CONFIRM_SECONDS"))),
    )
    await _maybe_start_booking(
        session, job, assignment, actor_kind=JobActorKind.WORKER, actor_id=actor_id, now=now
    )
    await _notify(session, "work.worker_arrived", day.id, assignment.employer_id, now=now)
    await _audit(session, "work.arrived", "work_day", day.id, actor_id=actor_id)
    return day


async def confirm_arrival(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_kind: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
) -> WorkDay:
    """Employer (or system after the auto-confirm window) arrival confirmation."""
    if day.status != "WORKER_ARRIVED":
        raise Conflict(details={"reason": "arrival_not_recorded", "status": day.status})
    previous = day.status
    day.status = "ARRIVAL_CONFIRMED"
    day.arrival_confirmed_at = now
    day.arrival_confirmed_by = actor_kind
    day.updated_at = now
    await _event(
        session,
        day,
        before=previous,
        after="ARRIVAL_CONFIRMED",
        actor_type=actor_kind,
        actor_id=actor_id,
        reason="work.arrival_confirmed",
        event_key=f"confirm-arrival:{day.id}:{actor_kind}",
        now=now,
    )
    await _cancel_timers(session, day.id, now, ("ARRIVAL_AUTO_CONFIRM",))
    event_type = (
        "work.arrival_confirmed_to_worker"
        if actor_kind == "employer"
        else "work.arrival_auto_confirmed"
    )
    await _notify(session, event_type, day.id, assignment.worker_id, now=now)
    await _audit(session, "work.arrival_confirmed", "work_day", day.id, actor_id=actor_id)
    return day


async def _apply_finish(
    session: TransactionSession,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_type: str,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """The shared finish transition: WORK_FINISHED + approval-clock timers.

    Used by the worker's ordinary tap at/after the scheduled end and by an
    employer's acceptance of a mutual early-finish request. Exactly one
    caller wins per day because both paths require ``ARRIVAL_CONFIRMED``
    under the day-row lock, so the approval timers are never duplicated.
    """
    previous = day.status
    day.status = "WORK_FINISHED"
    day.work_finished_at = now
    day.updated_at = now
    await _event(
        session,
        day,
        before=previous,
        after="WORK_FINISHED",
        actor_type=actor_type,
        actor_id=actor_id,
        reason="work.finished",
        event_key=f"finish:{day.id}",
        now=now,
    )
    await _cancel_timers(
        session,
        day.id,
        now,
        ("WORK_FINISH_REMINDER", "WORK_COMPLETION_OVERDUE", "ARRIVAL_AUTO_CONFIRM"),
    )
    window = int(await _setting(settings, "APPROVAL_WINDOW_SECONDS"))
    await scheduler.schedule(
        session,
        action_type="APPROVAL_REMINDER_12H",
        entity_type="work_unit",
        entity_id=day.id,
        run_at=now + dt.timedelta(hours=12),
    )
    await scheduler.schedule(
        session,
        action_type="APPROVAL_REMINDER_22H",
        entity_type="work_unit",
        entity_id=day.id,
        run_at=now + dt.timedelta(hours=22),
    )
    await scheduler.schedule(
        session,
        action_type="AUTO_APPROVE",
        entity_type="work_unit",
        entity_id=day.id,
        run_at=now + dt.timedelta(seconds=window),
    )
    await _notify(session, "work.finished", day.id, assignment.employer_id, now=now)
    await _audit(session, "work.finished", "work_day", day.id, actor_id=actor_id)


async def record_finish(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> WorkDay:
    """Worker "work finished" tap; starts the 24h employer review window.

    Ordinary (unilateral) completion is available only at/after the
    scheduled end. Inside the finish window ``[end - 60m, end)`` finishing
    early requires the employer's explicit acceptance of a mutual
    early-finish request (:func:`request_early_finish`); a pending request
    alone never finishes the day and silence never completes it. At/after
    the scheduled end the tap completes the day regardless of any pending
    request, which is superseded inside the same transition.
    """
    _require_live_assignment(assignment)
    if day.status != "ARRIVAL_CONFIRMED":
        raise Conflict(details={"reason": "arrival_not_confirmed", "status": day.status})
    window_opens_at = finish_window_opens_at(day.scheduled_end_at)
    if now < window_opens_at:
        raise Conflict(
            details={
                "reason": "finish_window_not_open",
                "window_opens_at": window_opens_at.isoformat(),
            }
        )
    if now < day.scheduled_end_at:
        raise Conflict(
            details={
                "reason": "early_finish_requires_mutual_agreement",
                "scheduled_end_at": day.scheduled_end_at.isoformat(),
            }
        )
    await _supersede_pending_finish_request(session, day, actor_id=actor_id, now=now)
    await _apply_finish(
        session,
        assignment,
        day,
        actor_type="worker",
        actor_id=actor_id,
        now=now,
        settings=settings,
    )
    return day


# ---------------------------------------------------------------------------
# Mutual early finish (finish window only; Part M M5)
# ---------------------------------------------------------------------------


async def _pending_finish_request(
    session: TransactionSession, day_id: uuid.UUID, *, lock: bool = False
) -> WorkFinishRequest | None:
    stmt = select(WorkFinishRequest).where(
        WorkFinishRequest.work_day_id == day_id,
        WorkFinishRequest.status == "PENDING",
    )
    if lock:
        stmt = stmt.with_for_update()
    return cast(WorkFinishRequest | None, await session.scalar(stmt))


async def _supersede_pending_finish_request(
    session: TransactionSession,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> WorkFinishRequest | None:
    """Retire a still-pending mutual request because the day finished normally."""
    request = await _pending_finish_request(session, day.id, lock=True)
    if request is None:
        return None
    request.status = "SUPERSEDED"
    request.decided_at = now
    request.decided_by = actor_id
    request.updated_at = now
    await _event(
        session,
        day,
        before=day.status,
        after=day.status,
        actor_type="worker",
        actor_id=actor_id,
        reason="work.early_finish_superseded",
        event_key=f"early-finish-supersede:{request.id}",
        now=now,
    )
    await _audit(
        session,
        "work.early_finish_superseded",
        "work_finish_request",
        request.id,
        actor_id=actor_id,
    )
    return request


async def request_early_finish(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
) -> WorkFinishRequest:
    """Worker asks to finish early inside ``[end - 60m, end)`` (M5).

    A request alone never finishes the day, starts no approval clock and
    schedules no timer: only the employer's explicit acceptance does. At
    most one request is pending per day (partial unique index backstop).
    """
    _require_live_assignment(assignment)
    if day.status != "ARRIVAL_CONFIRMED":
        raise Conflict(details={"reason": "arrival_not_confirmed", "status": day.status})
    window_opens_at = finish_window_opens_at(day.scheduled_end_at)
    if now < window_opens_at:
        raise Conflict(
            details={
                "reason": "finish_window_not_open",
                "window_opens_at": window_opens_at.isoformat(),
            }
        )
    if now >= day.scheduled_end_at:
        raise Conflict(
            details={
                "reason": "early_finish_window_closed",
                "scheduled_end_at": day.scheduled_end_at.isoformat(),
            }
        )
    if await _pending_finish_request(session, day.id) is not None:
        raise Conflict(details={"reason": "early_finish_request_already_pending"})
    request = WorkFinishRequest(
        assignment_id=assignment.id,
        work_day_id=day.id,
        requested_by=actor_id,
        status="PENDING",
        requested_at=now,
        created_at=now,
        updated_at=now,
    )
    session.raw.add(request)
    await session.flush()
    await _event(
        session,
        day,
        before=day.status,
        after=day.status,
        actor_type="worker",
        actor_id=actor_id,
        reason="work.early_finish_requested",
        event_key=f"early-finish-request:{request.id}",
        now=now,
    )
    await _notify(
        session,
        "work.early_finish_requested",
        request.id,
        assignment.employer_id,
        now=now,
        aggregate_type="work_finish_request",
    )
    await _audit(
        session,
        "work.early_finish_requested",
        "work_finish_request",
        request.id,
        actor_id=actor_id,
    )
    return request


async def respond_early_finish(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    request: WorkFinishRequest,
    *,
    actor_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
    settings: Any = None,
) -> WorkFinishRequest:
    """Employer accepts or rejects one pending mutual early-finish request.

    Acceptance finishes the day through the shared :func:`_apply_finish`
    transition (the only path that starts the approval clock before the
    scheduled end) and is refused once the scheduled end has passed — from
    then on the worker completes the day with the ordinary tap. Rejection
    leaves the day untouched; the worker may ask again inside the window.
    """
    _require_live_assignment(assignment)
    if request.status != "PENDING":
        raise Conflict(
            details={"reason": "early_finish_request_not_pending", "status": request.status}
        )
    if day.status != "ARRIVAL_CONFIRMED":
        raise Conflict(details={"reason": "arrival_not_confirmed", "status": day.status})
    if decision == "accept":
        if now >= day.scheduled_end_at:
            raise Conflict(
                details={
                    "reason": "early_finish_request_lapsed",
                    "scheduled_end_at": day.scheduled_end_at.isoformat(),
                }
            )
        request.status = "ACCEPTED"
        request.decided_at = now
        request.decided_by = actor_id
        request.updated_at = now
        await _event(
            session,
            day,
            before=day.status,
            after=day.status,
            actor_type="employer",
            actor_id=actor_id,
            reason="work.early_finish_accepted",
            event_key=f"early-finish-accept:{request.id}",
            now=now,
        )
        await _audit(
            session,
            "work.early_finish_accepted",
            "work_finish_request",
            request.id,
            actor_id=actor_id,
        )
        await _apply_finish(
            session,
            assignment,
            day,
            actor_type="employer",
            actor_id=actor_id,
            now=now,
            settings=settings,
        )
    else:
        request.status = "REJECTED"
        request.decided_at = now
        request.decided_by = actor_id
        request.updated_at = now
        await _event(
            session,
            day,
            before=day.status,
            after=day.status,
            actor_type="employer",
            actor_id=actor_id,
            reason="work.early_finish_rejected",
            event_key=f"early-finish-reject:{request.id}",
            now=now,
        )
        await _audit(
            session,
            "work.early_finish_rejected",
            "work_finish_request",
            request.id,
            actor_id=actor_id,
        )
    await _notify(
        session,
        "work.early_finish_decided",
        request.id,
        assignment.worker_id,
        now=now,
        aggregate_type="work_finish_request",
    )
    return request


# ---------------------------------------------------------------------------
# Wage proposals
# ---------------------------------------------------------------------------


async def _expire_pending_proposals(
    session: TransactionSession,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    now: dt.datetime,
    notify_parties: bool = True,
) -> None:
    """Expire any PENDING proposal for the day (approval/deadline semantics)."""
    pending = (
        (
            await session.execute(
                select(WageProposal)
                .where(WageProposal.work_day_id == day.id, WageProposal.status == "PENDING")
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for proposal in pending:
        proposal.status = "EXPIRED"
        proposal.responded_at = now
        proposal.responded_by = None
        proposal.updated_at = now
        await cancel_action(session, "WAGE_PROPOSAL_EXPIRE", proposal.id, now)
        if notify_parties:
            await _notify(
                session,
                "work.wage_proposal_decided",
                proposal.id,
                assignment.employer_id,
                now=now,
                suffix="expired",
                aggregate_type="wage_proposal",
            )
            await _notify(
                session,
                "work.wage_proposal_decided",
                proposal.id,
                assignment.worker_id,
                now=now,
                suffix="expired",
                aggregate_type="wage_proposal",
            )
        await _audit(
            session,
            "work.wage_proposal_expired",
            "wage_proposal",
            proposal.id,
            after={"kind": proposal.kind},
        )


async def create_wage_proposal(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    kind: str,
    amount_paise: int,
    reason: str | None,
    now: dt.datetime,
    settings: Any = None,
) -> WageProposal:
    """Employer reduction/bonus proposal inside the review window (M5)."""
    _require_live_assignment(assignment)
    if day.status != "WORK_FINISHED":
        raise Conflict(details={"reason": "day_not_in_review", "status": day.status})
    if await _has_open_financial_dispute(session, day.id):
        raise Conflict(details={"reason": "day_in_dispute"})
    pending = await session.scalar(
        select(WageProposal.id).where(
            WageProposal.work_day_id == day.id, WageProposal.status == "PENDING"
        )
    )
    if pending is not None:
        raise Conflict(details={"reason": "pending_proposal_exists"})
    if kind == "reduce":
        floor = await _setting(settings, "WAGE_FLOOR_PER_DAY_PAISE")
        due_now = due_paise(
            agreed_wage_paise=day.agreed_wage_paise,
            wage_adjustment_paise=day.wage_adjustment_paise,
        )
        if floor is None:
            # No authoritative floor configured: fail closed, never invent one.
            raise Conflict(details={"reason": "wage_floor_not_configured"})
        if due_now - amount_paise < int(floor):
            raise Conflict(details={"reason": "reduction_below_wage_floor"})
    else:
        accepted = await _accepted_bonus_total(session, day.id)
        if await _bonus_cap_exceeded(
            settings,
            agreed_wage_paise=day.agreed_wage_paise,
            total_bonus_paise=accepted + amount_paise,
        ):
            raise Conflict(details={"reason": "bonus_exceeds_cap"})
    expires_at = now + dt.timedelta(
        seconds=int(await _setting(settings, "WAGE_PROPOSAL_TTL_SECONDS"))
    )
    proposal = WageProposal(
        assignment_id=assignment.id,
        work_day_id=day.id,
        session_id=None,
        proposed_by=actor_id,
        kind=kind,
        amount_paise=amount_paise,
        reason=reason or ("wage_reduction" if kind == "reduce" else "wage_bonus"),
        status="PENDING",
        expires_at=expires_at,
        created_at=now,
        updated_at=now,
    )
    session.raw.add(proposal)
    await session.flush()
    await scheduler.schedule(
        session,
        action_type="WAGE_PROPOSAL_EXPIRE",
        entity_type="wage_proposal",
        entity_id=proposal.id,
        run_at=expires_at,
    )
    await _notify(
        session,
        "work.wage_proposal_received",
        proposal.id,
        assignment.worker_id,
        now=now,
        aggregate_type="wage_proposal",
    )
    await _audit(
        session,
        "work.wage_proposal_created",
        "wage_proposal",
        proposal.id,
        actor_id=actor_id,
        after={"kind": kind, "amount_paise": amount_paise},
    )
    return proposal


async def expire_wage_proposal(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    proposal: WageProposal,
    *,
    now: dt.datetime,
) -> WageProposal:
    """Timer expiry of one pending proposal; never extends the review window."""
    proposal.status = "EXPIRED"
    proposal.responded_at = now
    proposal.responded_by = None
    proposal.updated_at = now
    for user_id in (assignment.employer_id, assignment.worker_id):
        await _notify(
            session,
            "work.wage_proposal_decided",
            proposal.id,
            user_id,
            now=now,
            suffix="expired",
            aggregate_type="wage_proposal",
        )
    await _audit(session, "work.wage_proposal_expired", "wage_proposal", proposal.id)
    return proposal


async def _check_reduction_floor(settings: Any, day: WorkDay, amount_paise: int) -> None:
    floor = await _setting(settings, "WAGE_FLOOR_PER_DAY_PAISE")
    if floor is None:
        raise Conflict(details={"reason": "wage_floor_not_configured"})
    due_after = (
        due_paise(
            agreed_wage_paise=day.agreed_wage_paise,
            wage_adjustment_paise=day.wage_adjustment_paise,
        )
        - amount_paise
    )
    if due_after < int(floor):
        raise Conflict(details={"reason": "reduction_below_wage_floor"})


async def respond_wage_proposal(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    proposal: WageProposal,
    *,
    actor_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
    settings: Any = None,
) -> WageProposal:
    """Worker accept/reject. Accepting a reduction settles at the reduced due."""
    if proposal.status != "PENDING":
        raise Conflict(details={"reason": "proposal_not_pending", "status": proposal.status})
    if proposal.expires_at is not None and now >= proposal.expires_at:
        raise Conflict(details={"reason": "wage_proposal_expired"})
    if day.status != "WORK_FINISHED":
        raise Conflict(details={"reason": "day_not_in_review", "status": day.status})
    if decision == "reject":
        proposal.status = "REJECTED"
        proposal.responded_at = now
        proposal.responded_by = actor_id
        proposal.updated_at = now
        await cancel_action(session, "WAGE_PROPOSAL_EXPIRE", proposal.id, now)
        await _notify(
            session,
            "work.wage_proposal_decided",
            proposal.id,
            assignment.employer_id,
            now=now,
            suffix="rejected",
            aggregate_type="wage_proposal",
        )
        await _audit(
            session,
            "work.wage_proposal_rejected",
            "wage_proposal",
            proposal.id,
            actor_id=actor_id,
        )
        return proposal
    # decision == "accept"
    if proposal.kind == "reduce":
        await _check_reduction_floor(settings, day, proposal.amount_paise)
        proposal.status = "ACCEPTED"
        proposal.responded_at = now
        proposal.responded_by = actor_id
        proposal.updated_at = now
        day.wage_adjustment_paise -= proposal.amount_paise
        day.updated_at = now
        await cancel_action(session, "WAGE_PROPOSAL_EXPIRE", proposal.id, now)
        await _notify(
            session,
            "work.wage_proposal_decided",
            proposal.id,
            assignment.employer_id,
            now=now,
            suffix="accepted",
            aggregate_type="wage_proposal",
        )
        await _audit(
            session,
            "work.wage_proposal_accepted",
            "wage_proposal",
            proposal.id,
            actor_id=actor_id,
            after={"kind": "reduce", "amount_paise": proposal.amount_paise},
        )
        # E4: accept -> release the reduced amount, refund the rest.
        await approve_day(
            session,
            job,
            assignment,
            day,
            actor_kind="employer",
            actor_id=assignment.employer_id,
            now=now,
            settings=settings,
            bonus_paise=0,
        )
        return proposal
    # kind == "bonus": acceptance records the agreed adjustment; the top-up
    # tranche is funded as part of the approval that follows.
    accepted = await _accepted_bonus_total(session, day.id)
    if await _bonus_cap_exceeded(
        settings,
        agreed_wage_paise=day.agreed_wage_paise,
        total_bonus_paise=accepted + proposal.amount_paise,
    ):
        raise Conflict(details={"reason": "bonus_exceeds_cap"})
    proposal.status = "ACCEPTED"
    proposal.responded_at = now
    proposal.responded_by = actor_id
    proposal.updated_at = now
    day.wage_adjustment_paise += proposal.amount_paise
    day.updated_at = now
    await cancel_action(session, "WAGE_PROPOSAL_EXPIRE", proposal.id, now)
    await _notify(
        session,
        "work.wage_proposal_decided",
        proposal.id,
        assignment.employer_id,
        now=now,
        suffix="accepted",
        aggregate_type="wage_proposal",
    )
    await _audit(
        session,
        "work.wage_proposal_accepted",
        "wage_proposal",
        proposal.id,
        actor_id=actor_id,
        after={"kind": "bonus", "amount_paise": proposal.amount_paise},
    )
    return proposal


# ---------------------------------------------------------------------------
# Approval and settlement initiation
# ---------------------------------------------------------------------------


async def _ensure_bonus_topup(
    session: TransactionSession,
    assignment: BookingAssignment,
    day: WorkDay,
    total_bonus_paise: int,
    *,
    now: dt.datetime,
) -> dict[str, Any] | None:
    """Create (or reuse) the bonus top-up tranche and its funding order.

    The tranche is created by the work lifecycle (not the generic Prompt 14
    top-up verb) because its funding deadline must run from the approval
    instant, not from the scheduled shift end that has already passed.
    """
    if total_bonus_paise <= 0:
        return None
    account = await session.scalar(
        select(PaymentAccount).where(
            PaymentAccount.user_id == assignment.worker_id,
            PaymentAccount.provider == "mock",
        )
    )
    if account is None or account.kyc_status != "verified" or account.verified_at is None:
        raise Conflict(details={"reason": "provider_verified_payout_account_required"})
    occurrence = f"topup:bonus:{day.id}"
    tranche = await session.scalar(
        select(EscrowTranche)
        .where(
            EscrowTranche.assignment_id == assignment.id,
            EscrowTranche.occurrence_key == occurrence,
        )
        .with_for_update()
    )
    if tranche is not None:
        if tranche.amount_paise != total_bonus_paise:
            raise Conflict(details={"reason": "bonus_topup_identity_conflict"})
        if tranche.status == "FUNDED":
            return {"tranche_id": str(tranche.id), "status": "funded", "checkout": None}
        return await order_for(session, assignment=assignment, tranche=tranche, now=now)
    window_seconds = int(assignment.terms_snapshot.get("funding_window_seconds", 7200))
    tranche = EscrowTranche(
        assignment_id=assignment.id,
        payment_mode="ESCROW",
        work_day_id=day.id,
        session_id=None,
        kind="topup",
        occurrence_key=occurrence,
        amount_paise=total_bonus_paise,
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
        "work.bonus_topup_created",
        "work_day",
        day.id,
        after={"tranche_id": str(tranche.id), "amount_paise": total_bonus_paise},
    )
    return result


async def _release_bonus_tranche(
    session: TransactionSession,
    assignment: BookingAssignment,
    day: WorkDay,
    tranche: EscrowTranche,
    *,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
) -> None:
    """Release a funded bonus top-up for an approved day (idempotent)."""
    if tranche.status != "FUNDED":
        return
    await release_tranche(
        session,
        tranche_id=tranche.id,
        worker_amount=tranche.amount_paise,
        reason=f"work-bonus:{day.id}",
        actor=actor_id,
        now=now,
        refund_remainder=False,
    )


async def on_topup_funded(
    session: TransactionSession, tranche: EscrowTranche, *, now: dt.datetime
) -> None:
    """Capture hook: a bonus top-up funded after approval releases at once."""
    if tranche.work_day_id is None:
        # Prompt 16: hourly bonus/overage occurrences release on their own
        # identity, once, from the funded occurrence's own principal.
        from app.modules.work.hourly_lifecycle import on_hourly_topup_funded

        await on_hourly_topup_funded(session, tranche, now=now)
        return
    day = await session.scalar(
        select(WorkDay).where(WorkDay.id == tranche.work_day_id).with_for_update()
    )
    # PAID included: the base wage may already have settled (and flipped the
    # day to PAID) before the optional bonus was funded; the bonus still
    # belongs to the worker once its top-up is captured.
    if day is None or day.status not in {"APPROVED", "AUTO_APPROVED", "PAID"}:
        return
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == tranche.assignment_id)
    )
    if assignment is None:
        return
    await _release_bonus_tranche(session, assignment, day, tranche, actor_id=None, now=now)


async def approve_day(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_kind: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
    settings: Any = None,
    bonus_paise: int = 0,
    running_action_type: str | None = None,
) -> dict[str, Any]:
    """Approve a finished day and initiate settlement (never marks PAID).

    ESCROW releases the base due from the base tranche (refunding any
    reduction remainder) and funds the bonus through a top-up tranche;
    RECORD_ONLY establishes the external DUE obligation. Provider/external
    confirmation flips the day to PAID in the completion hooks.
    """
    if day.status != "WORK_FINISHED":
        raise Conflict(details={"reason": "day_not_in_review", "status": day.status})
    if await _has_open_financial_dispute(session, day.id):
        raise Conflict(details={"reason": "day_in_dispute"})
    accepted_bonus = await _accepted_bonus_total(session, day.id)
    total_bonus = accepted_bonus + bonus_paise
    if total_bonus < 0 or await _bonus_cap_exceeded(
        settings, agreed_wage_paise=day.agreed_wage_paise, total_bonus_paise=total_bonus
    ):
        raise Conflict(details={"reason": "bonus_exceeds_cap"})
    base_tranche: EscrowTranche | None = None
    if assignment.payment_mode == "ESCROW":
        base_tranche = await _base_tranche(session, assignment.id, day.id)
        if base_tranche is None or base_tranche.funded_at is None:
            raise Conflict(details={"reason": "base_tranche_not_funded"})
        if base_tranche.status == "ON_HOLD_DISPUTE":
            raise Conflict(details={"reason": "day_in_dispute"})
    await _expire_pending_proposals(session, assignment, day, now=now)
    day.wage_adjustment_paise += bonus_paise
    due_total = due_paise(
        agreed_wage_paise=day.agreed_wage_paise,
        wage_adjustment_paise=day.wage_adjustment_paise,
    )
    base_due = due_total - total_bonus
    if base_due < 0:  # pragma: no cover - guarded by proposal/cap validation
        raise Conflict(details={"reason": "bonus_exceeds_due"})
    previous = day.status
    day.status = "AUTO_APPROVED" if actor_kind == "system" else "APPROVED"
    day.approved_at = now
    day.approved_by = actor_kind
    day.updated_at = now
    await _event(
        session,
        day,
        before=previous,
        after=day.status,
        actor_type=actor_kind,
        actor_id=actor_id,
        reason="work.approved" if actor_kind != "system" else "work.auto_approved",
        event_key=f"approve:{day.id}:{actor_kind}",
        now=now,
    )
    await _cancel_timers(
        session,
        day.id,
        now,
        ("APPROVAL_REMINDER_12H", "APPROVAL_REMINDER_22H", "AUTO_APPROVE"),
        skip=running_action_type,
    )
    topup_result: dict[str, Any] | None = None
    if assignment.payment_mode == "ESCROW":
        assert base_tranche is not None
        if total_bonus > 0:
            topup_result = await _ensure_bonus_topup(session, assignment, day, total_bonus, now=now)
            existing_topup = await session.scalar(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == assignment.id,
                    EscrowTranche.occurrence_key == f"topup:bonus:{day.id}",
                )
            )
            if existing_topup is not None and existing_topup.status == "FUNDED":
                await _release_bonus_tranche(
                    session, assignment, day, existing_topup, actor_id=actor_id, now=now
                )
        await release_tranche(
            session,
            tranche_id=base_tranche.id,
            worker_amount=base_due,
            reason=f"work-approve:{day.id}",
            actor=actor_id,
            now=now,
            refund_remainder=True,
        )
    else:  # RECORD_ONLY: approval establishes the obligation, never payment.
        if due_total > 0:
            record = await session.scalar(
                select(ExternalPaymentRecord)
                .where(
                    ExternalPaymentRecord.work_day_id == day.id,
                    ExternalPaymentRecord.kind == "primary",
                )
                .with_for_update()
            )
            if record is None:
                record = ExternalPaymentRecord(
                    assignment_id=assignment.id,
                    payment_mode="RECORD_ONLY",
                    work_day_id=day.id,
                    session_id=None,
                    agreed_due_paise=due_total,
                    confirmed_total_paise=0,
                    balance_paise=due_total,
                    state="OUTSTANDING",
                    version=1,
                )
                session.raw.add(record)
                await session.flush()
            elif record.agreed_due_paise != due_total:
                raise Conflict(details={"reason": "obligation_amount_changed"})
            day.payment_state = "DUE"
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
            await _notify(
                session,
                "external_payment.due",
                record.id,
                assignment.worker_id,
                now=now,
                aggregate_type="external_payment_record",
                payload={"user_id": str(assignment.worker_id), "update_kind": "due"},
            )
            await _notify(
                session,
                "external_payment.due",
                record.id,
                assignment.employer_id,
                now=now,
                aggregate_type="external_payment_record",
                payload={"user_id": str(assignment.employer_id), "update_kind": "due"},
            )
        else:
            day.payment_state = "SETTLED"
            day.status = "PAID"
            await _event(
                session,
                day,
                before="APPROVED",
                after="PAID",
                actor_type="system",
                actor_id=None,
                reason="work.paid_zero_due",
                event_key=f"paid:{day.id}",
                now=now,
            )
    await _audit(
        session,
        "work.approved",
        "work_day",
        day.id,
        actor_id=actor_id,
        after={"status": day.status, "due_paise": due_total, "bonus_paise": total_bonus},
    )
    if actor_kind == "system":
        await _honour(
            session,
            user_id=assignment.employer_id,
            role="employer",
            event_type="employer_silent_review",
            scope_type="work_day",
            scope_id=str(day.id),
            reason="employer_silent_review",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=settings,
            evidence={
                "work_day_id": str(day.id),
                "review_window_expired": True,
                "auto_approved": True,
            },
        )
    result: dict[str, Any] = {"status": day.status, "due_paise": due_total}
    if topup_result is not None:
        result["bonus_topup"] = topup_result
    await maybe_complete_job(
        session,
        job,
        assignment,
        now=now,
        settings=settings,
        running_action_type=running_action_type,
    )
    return result


# ---------------------------------------------------------------------------
# Absence / no-show
# ---------------------------------------------------------------------------


async def _refund_day_base(
    session: TransactionSession,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    reason: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
) -> None:
    if assignment.payment_mode != "ESCROW":
        return
    tranche = await _base_tranche(session, assignment.id, day.id)
    if tranche is None:
        return
    if tranche.funded_at is None:
        # Partially captured but never funded: refund whatever was captured.
        from sqlalchemy import func

        from app.db.models.payments import PaymentCapture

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


async def mark_absent(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> WorkDay:
    """Employer marks an excused absence: refunded, no Honour penalty (E4)."""
    _require_live_assignment(assignment)
    if day.status not in PRE_FINISH_DAY_STATES or day.status == "UNFUNDED":
        raise Conflict(details={"reason": "day_not_markable_absent", "status": day.status})
    previous = day.status
    day.status = "ABSENT"
    day.worker_notified_absence = True
    day.updated_at = now
    await _event(
        session,
        day,
        before=previous,
        after="ABSENT",
        actor_type="employer",
        actor_id=actor_id,
        reason="work.absent",
        event_key=f"absent:{day.id}",
        now=now,
    )
    await _cancel_timers(session, day.id, now, _DAY_TIMERS)
    await _refund_day_base(
        session, assignment, day, reason=f"absent-refund:{day.id}", actor_id=actor_id, now=now
    )
    await _audit(session, "work.absent", "work_day", day.id, actor_id=actor_id)
    await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    return day


async def declare_no_show(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_kind: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
    settings: Any = None,
) -> WorkDay:
    """Declare a verified no-show at/after the frozen cutoff (M5).

    Never fires once an arrival is recorded. An unfunded ESCROW shift is not
    a worker no-show: the day becomes UNFUNDED (worker free without penalty)
    and the rolling-funding machinery owns the rest.
    """
    _require_live_assignment(assignment)
    if day.status != "SCHEDULED" or day.worker_arrived_at is not None:
        raise Conflict(details={"reason": "arrival_already_recorded", "status": day.status})
    declare_seconds, _reminder_seconds = _booking_no_show_policy(assignment)
    cutoff = no_show_cutoff(day.scheduled_start_at, day.scheduled_end_at, declare_seconds)
    if now < cutoff:
        raise Conflict(
            details={"reason": "no_show_cutoff_not_reached", "cutoff": cutoff.isoformat()}
        )
    if await _has_open_financial_dispute(session, day.id):
        raise Conflict(details={"reason": "day_in_dispute"})
    if assignment.payment_mode == "ESCROW":
        tranche = await _base_tranche(session, assignment.id, day.id)
        if tranche is None or tranche.funded_at is None:
            previous = day.status
            day.status = "UNFUNDED"
            day.updated_at = now
            await _event(
                session,
                day,
                before=previous,
                after="UNFUNDED",
                actor_type="system",
                actor_id=None,
                reason="work.unfunded_at_cutoff",
                event_key=f"declare-unfunded:{day.id}",
                now=now,
            )
            await _cancel_timers(
                session,
                day.id,
                now,
                (
                    "NO_SHOW_REMINDER",
                    "NO_SHOW_DECLARE",
                    "WORK_FINISH_REMINDER",
                    "WORK_COMPLETION_OVERDUE",
                ),
            )
            await _refund_day_base(
                session,
                assignment,
                day,
                reason=f"unfunded-refund:{day.id}",
                actor_id=actor_id,
                now=now,
            )
            await _audit(session, "work.unfunded_at_cutoff", "work_day", day.id)
            return day
    previous = day.status
    day.status = "NO_SHOW"
    day.no_show_declared_at = now
    day.updated_at = now
    await _event(
        session,
        day,
        before=previous,
        after="NO_SHOW",
        actor_type=actor_kind,
        actor_id=actor_id,
        reason="work.no_show_declared",
        event_key=f"no-show:{day.id}:{actor_kind}",
        now=now,
    )
    await _cancel_timers(
        session,
        day.id,
        now,
        (
            "NO_SHOW_REMINDER",
            "ARRIVAL_AUTO_CONFIRM",
            "WORK_FINISH_REMINDER",
            "WORK_COMPLETION_OVERDUE",
        ),
    )
    await _refund_day_base(
        session,
        assignment,
        day,
        reason=f"no-show-refund:{day.id}",
        actor_id=actor_id,
        now=now,
    )
    await _honour(
        session,
        user_id=assignment.worker_id,
        role="worker",
        event_type="worker_no_show",
        scope_type="work_day",
        scope_id=str(day.id),
        reason="worker_no_show",
        actor_type="system" if actor_kind == "system" else "user",
        actor_id=actor_id,
        now=now,
        settings=settings,
        evidence={
            "work_day_id": str(day.id),
            "no_fault_exception": False,
            "arrival_recorded": False,
        },
    )
    decision_seconds = int(await _setting(settings, "NO_SHOW_EMPLOYER_DECISION_SECONDS"))
    await scheduler.schedule(
        session,
        action_type="NO_SHOW_DECISION_EXPIRE",
        entity_type="work_unit",
        entity_id=day.id,
        run_at=now + dt.timedelta(seconds=decision_seconds),
    )
    await _notify(session, "work.no_show_declared", day.id, assignment.employer_id, now=now)
    await _notify(session, "work.no_show_declared", day.id, assignment.worker_id, now=now)
    await _audit(session, "work.no_show_declared", "work_day", day.id, actor_id=actor_id)
    await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    return day


async def report_no_show(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    actor_id: uuid.UUID,
    now: dt.datetime,
    settings: Any = None,
) -> WorkDay:
    """Employer early report: evidence only until the cutoff, then declare."""
    _require_live_assignment(assignment)
    declare_seconds, _reminder_seconds = _booking_no_show_policy(assignment)
    cutoff = no_show_cutoff(day.scheduled_start_at, day.scheduled_end_at, declare_seconds)
    if day.status == "SCHEDULED" and now >= cutoff:
        return await declare_no_show(
            session,
            job,
            assignment,
            day,
            actor_kind="employer",
            actor_id=actor_id,
            now=now,
            settings=settings,
        )
    await _event(
        session,
        day,
        before=day.status,
        after=day.status,
        actor_type="employer",
        actor_id=actor_id,
        reason="work.no_show_reported",
        event_key=f"no-show-report:{day.id}:{actor_id}:{now.isoformat()}",
        now=now,
    )
    await _audit(
        session,
        "work.no_show_reported",
        "work_day",
        day.id,
        actor_id=actor_id,
        after={"cutoff": cutoff.isoformat()},
    )
    return day


async def _pending_no_show_days(
    session: TransactionSession, assignment_id: uuid.UUID
) -> list[WorkDay]:
    days = (
        (
            await session.execute(
                select(WorkDay)
                .where(WorkDay.assignment_id == assignment_id, WorkDay.status == "NO_SHOW")
                .order_by(WorkDay.work_date)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    result: list[WorkDay] = []
    for day in days:
        decided = await session.scalar(
            select(WorkDayEvent.id).where(
                WorkDayEvent.work_day_id == day.id,
                WorkDayEvent.event_key.like(f"noshow-decision:{day.id}:%"),
            )
        )
        if decided is None:
            result.append(day)
    return result


async def _rearm_job_expiry(
    session: TransactionSession,
    *,
    job: Job,
    now: dt.datetime,
    settings: Any,
) -> None:
    """Re-arm the Prompt 10 ``JOB_EXPIRE`` obligation for a relisted job.

    Mirrors ``RequestService._rearm_job_expiry`` (D-12-08): a pending
    generation is superseded so history stays bounded to one live row,
    otherwise a strictly newer generation is scheduled. When the
    authoritative deadline is already past the listing is left without a
    timer rather than arming one in the past; the request-path expiry gate
    still refuses new offers against it (fail closed).
    """
    from app.modules.jobs.service import JOB_ENTITY, JOB_EXPIRE, expiry_deadline
    from app.modules.scheduler import repository as scheduler_repository

    idle_days = int(await _setting(settings, "JOB_IDLE_EXPIRY_DAYS"))
    due = expiry_deadline(
        start_date=job.start_date,
        created_at=job.created_at,
        last_activity_at=job.last_activity_at,
        idle_days=idle_days,
    )
    if due <= now:
        return
    payload = {
        "job_id": str(job.id),
        "start_date": job.start_date.isoformat(),
        "deadline": due.isoformat(),
        "activity_anchor": (job.last_activity_at or job.created_at).isoformat(),
    }
    superseded = True
    try:
        await scheduler.supersede(
            session,
            action_type=JOB_EXPIRE,
            entity_id=job.id,
            run_at=due,
            payload=payload,
            reason="job_reopened",
            now=now,
        )
    except scheduler.InvalidActionStateError:
        superseded = False
    if not superseded:
        generation = await scheduler_repository.latest_generation(session, JOB_EXPIRE, job.id)
        await session.flush()
        await scheduler.schedule(
            session,
            action_type=JOB_EXPIRE,
            entity_type=JOB_ENTITY,
            entity_id=job.id,
            run_at=due,
            payload=payload,
            generation=generation + 1,
        )


async def decide_no_show(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    *,
    decision: str,
    actor_kind: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    """Employer (or the 24h expiry) decision after a verified no-show.

    Remaining unworked days of this assignment are cancelled and their
    reservations/tranches released/refunded either way — history is never
    rewritten. ``reopen`` returns the listing to OPEN only when a cancelled
    day was still in the future; with no future dates the job completes.
    """
    _require_live_assignment(assignment)
    pending = await _pending_no_show_days(session, assignment.id)
    if not pending:
        raise Conflict(details={"reason": "no_pending_no_show_decision"})
    remaining = (
        (
            await session.execute(
                select(WorkDay)
                .where(
                    WorkDay.assignment_id == assignment.id,
                    WorkDay.status.in_(("SCHEDULED", "UNFUNDED")),
                )
                .order_by(WorkDay.work_date)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    future_remaining = [d for d in remaining if d.scheduled_start_at > now]
    reservations = (
        (
            await session.execute(
                select(BookingReservation)
                .where(
                    BookingReservation.assignment_id == assignment.id,
                    BookingReservation.active.is_(True),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for day in remaining:
        previous = day.status
        day.status = "CANCELLED"
        day.updated_at = now
        await _event(
            session,
            day,
            before=previous,
            after="CANCELLED",
            actor_type=actor_kind,
            actor_id=actor_id,
            reason="work.cancelled_no_show_decision",
            event_key=f"noshow-cancel:{day.id}",
            now=now,
        )
        await _cancel_timers(session, day.id, now, _DAY_TIMERS)
        for reservation in reservations:
            if reservation.slot.lower == day.scheduled_start_at:
                reservation.active = False
        await _refund_day_base(
            session,
            assignment,
            day,
            reason=f"noshow-decision-refund:{day.id}",
            actor_id=actor_id,
            now=now,
        )
    for day in pending:
        await _event(
            session,
            day,
            before="NO_SHOW",
            after="NO_SHOW",
            actor_type=actor_kind,
            actor_id=actor_id,
            reason=f"work.no_show_decision_{decision}",
            event_key=f"noshow-decision:{day.id}:{decision}",
            now=now,
        )
        await _cancel_timers(session, day.id, now, ("NO_SHOW_DECISION_EXPIRE",))
        # The no-show slot itself is unworked: release its reservation too
        # (worked/completed days keep theirs as the booking record).
        for reservation in reservations:
            if reservation.slot.lower == day.scheduled_start_at:
                reservation.active = False
    actor_type_name = actor_kind
    if decision == "cancel":
        assignment.status = "cancelled"
        assignment.ended_at = now
        assignment.updated_at = now
        edge = edge_for(Transition.CANCEL, job.status)
        previous_job = job.status
        job.status = edge.to_status
        job.cancelled_by = actor_type_name
        job.cancel_reason = "no_show_decision"
        job.cancelled_at = now
        job.version = int(job.version) + 1
        job.updated_at = now
        session.raw.add(
            JobStatusEvent(
                job_id=job.id,
                from_status=previous_job,
                to_status=edge.to_status,
                actor_type=actor_type_name,
                actor_id=actor_id,
                reason="work.no_show_decision_cancel",
                occurrence_key=occurrence_key(Transition.CANCEL, job.id, str(assignment.id)),
                created_at=now,
            )
        )
        await _notify(
            session,
            "job.cancelled",
            job.id,
            assignment.worker_id,
            now=now,
            aggregate_type="job",
            payload={
                "user_id": str(assignment.worker_id),
                "job_id": str(job.id),
                "origin": "employer",
            },
        )
    elif future_remaining:
        assignment.status = "cancelled"
        assignment.ended_at = now
        assignment.updated_at = now
        # The relisted job advertises only the still-future dates: past shifts
        # are never reopened (Part M1), so the listing's start moves to the
        # first remaining date and the span shrinks accordingly. The old
        # assignment's rows (work days, tranches, snapshot) are immutable
        # history; a replacement booking derives fresh rows for the remaining
        # dates only. Refreshing the activity anchor makes the reopen itself
        # the qualifying activity that re-arms the Prompt 10 idle deadline.
        remaining_start = future_remaining[0].work_date
        job.start_date = remaining_start
        if job.days_count is not None:
            job.days_count = (job.end_date - remaining_start).days + 1
        job.last_activity_at = now
        await _rearm_job_expiry(session, job=job, now=now, settings=settings)
        edge = edge_for(Transition.REOPEN, job.status)
        previous_job = job.status
        job.status = edge.to_status
        job.version = int(job.version) + 1
        job.updated_at = now
        session.raw.add(
            JobStatusEvent(
                job_id=job.id,
                from_status=previous_job,
                to_status=edge.to_status,
                actor_type=actor_type_name,
                actor_id=actor_id,
                reason="work.no_show_decision_reopen",
                occurrence_key=occurrence_key(Transition.REOPEN, job.id, str(assignment.id)),
                created_at=now,
            )
        )
        for user_id, role_name in (
            (assignment.employer_id, "employer"),
            (assignment.worker_id, "worker"),
        ):
            await _notify(
                session,
                "job.reopened",
                job.id,
                user_id,
                now=now,
                suffix=f"noshow:{pending[0].id}",
                aggregate_type="job",
                payload={"user_id": str(user_id), "job_id": str(job.id), "role": role_name},
            )
    else:
        # No future dates remain: the assignment simply completes below.
        await maybe_complete_job(session, job, assignment, now=now, settings=settings)
    await _audit(
        session,
        "work.no_show_decision",
        "job",
        job.id,
        actor_id=actor_id,
        after={"decision": decision, "cancelled_days": [str(d.id) for d in remaining]},
    )
    return {"decision": decision, "job_status": job.status, "cancelled_days": len(remaining)}


# ---------------------------------------------------------------------------
# Settlement confirmation hooks and job completion cascade
# ---------------------------------------------------------------------------


async def on_unit_payment_settled(
    session: TransactionSession,
    day: WorkDay,
    *,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """ESCROW hook: confirmed settlement flips APPROVED -> PAID exactly once."""
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == day.assignment_id)
    )
    job = await session.scalar(select(Job).where(Job.id == day.job_id))
    if assignment is None or job is None:
        return
    if (
        assignment.payment_mode == "ESCROW"
        and day.status in {"APPROVED", "AUTO_APPROVED"}
        and day.payment_state == "SETTLED"
    ):
        previous = day.status
        day.status = "PAID"
        day.updated_at = now
        await _event(
            session,
            day,
            before=previous,
            after="PAID",
            actor_type="system",
            actor_id=None,
            reason="work.paid_provider_confirmed",
            event_key=f"paid:{day.id}",
            now=now,
        )
        await _audit(session, "work.paid", "work_day", day.id)
    await maybe_complete_job(session, job, assignment, now=now, settings=settings)


async def on_external_settled(
    session: TransactionSession,
    assignment: BookingAssignment,
    day: WorkDay,
    *,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """RECORD_ONLY hook: worker-confirmed full receipt flips APPROVED -> PAID."""
    job = await session.scalar(select(Job).where(Job.id == day.job_id))
    if job is None:
        return
    if day.status in {"APPROVED", "AUTO_APPROVED"} and day.payment_state == "SETTLED":
        previous = day.status
        day.status = "PAID"
        day.updated_at = now
        await _event(
            session,
            day,
            before=previous,
            after="PAID",
            actor_type="system",
            actor_id=None,
            reason="work.paid_external_confirmed",
            event_key=f"paid:{day.id}",
            now=now,
        )
        await _audit(session, "work.paid", "work_day", day.id)
    await maybe_complete_job(session, job, assignment, now=now, settings=settings)


async def _employer_on_time_ok(
    session: TransactionSession, assignment: BookingAssignment, days: list[WorkDay]
) -> bool:
    if any(day.approved_by == "system" for day in days):
        return False
    if assignment.payment_mode == "ESCROW":
        tranches = (
            (
                await session.execute(
                    select(EscrowTranche).where(
                        EscrowTranche.assignment_id == assignment.id,
                        EscrowTranche.kind == "day",
                    )
                )
            )
            .scalars()
            .all()
        )
        for tranche in tranches:
            if tranche.funded_at is None:
                return False
            if (
                tranche.funding_deadline is not None
                and tranche.funded_at > tranche.funding_deadline
            ):
                return False
    return True


async def _pending_no_show_sessions(
    session: TransactionSession, assignment_id: uuid.UUID
) -> list[HourlySession]:
    """Hourly NO_SHOW sessions whose 24h employer decision is still open."""
    rows = (
        (
            await session.execute(
                select(HourlySession)
                .where(
                    HourlySession.assignment_id == assignment_id,
                    HourlySession.status == "NO_SHOW",
                )
                .order_by(HourlySession.scheduled_start_at)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    result: list[HourlySession] = []
    for row in rows:
        decided = await session.scalar(
            select(HourlySessionEvent.id).where(
                HourlySessionEvent.session_id == row.id,
                HourlySessionEvent.event_key.like(f"hourly:{row.id}:no_show_decision:%"),
            )
        )
        if decided is None:
            result.append(row)
    return result


async def _hourly_completion_honour(
    session: TransactionSession,
    *,
    assignment: BookingAssignment,
    sessions: list[HourlySession],
    now: dt.datetime,
    settings: Any,
) -> None:
    """Completion rewards for an hourly job (Prompt 16 item 7 / Part M M6).

    Only actually paid work qualifies: a PAID session that earned nothing (an
    independent zero-due outcome) must not mint a completed-work reward, and
    the employer's on-time reward additionally requires its own timely approval
    plus confirmed funding/payment.
    """
    earning = [row for row in sessions if (row.final_amount_paise or 0) > 0]
    if not earning:
        return
    first = earning[0]
    base = await _base_tranche(session, assignment.id, first.id)
    # Honour evidence is a shared, strict contract (extra fields forbidden), so
    # the hourly unit identity rides in ``payment_reference``.
    evidence: dict[str, Any] = {
        "assignment_id": str(assignment.id),
        "completed_at": now.isoformat(),
        "payment_confirmed": True,
        "payment_mode": assignment.payment_mode,
        "payment_reference": str(base.id) if base is not None else str(first.id),
    }
    if assignment.payment_mode == "RECORD_ONLY":
        evidence["external_payment_confirmed"] = True
    for user_id, role in ((assignment.worker_id, "worker"), (assignment.employer_id, "employer")):
        await _honour(
            session,
            user_id=user_id,
            role=role,
            event_type="completed_work",
            scope_type="assignment",
            scope_id=str(assignment.id),
            reason="completed_work",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=settings,
            evidence=evidence,
        )
    if all(row.approved_by == "employer" for row in sessions) and await _hourly_funding_on_time(
        session, assignment, sessions
    ):
        await _honour(
            session,
            user_id=assignment.employer_id,
            role="employer",
            event_type="employer_on_time",
            scope_type="assignment",
            scope_id=str(assignment.id),
            reason="employer_on_time",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=settings,
            evidence={
                "assignment_id": str(assignment.id),
                "payment_mode": assignment.payment_mode,
                "funding_on_time": True if assignment.payment_mode == "ESCROW" else None,
                "approval_on_time": True,
                "payment_on_time": True,
            },
        )


async def _hourly_funding_on_time(
    session: TransactionSession,
    assignment: BookingAssignment,
    sessions: list[HourlySession],
) -> bool:
    if assignment.payment_mode != "ESCROW":
        return True
    tranches = (
        (
            await session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == assignment.id,
                    EscrowTranche.kind == "hourly",
                )
            )
        )
        .scalars()
        .all()
    )
    if not tranches:
        return False
    for tranche in tranches:
        if tranche.funded_at is None:
            return False
        if tranche.funding_deadline is not None and tranche.funded_at > tranche.funding_deadline:
            return False
    return True


async def maybe_complete_job(
    session: TransactionSession,
    job: Job,
    assignment: BookingAssignment,
    *,
    now: dt.datetime,
    settings: Any = None,
    running_action_type: str | None = None,
) -> bool:
    """Derive job COMPLETED exactly once when every unit is terminal.

    A DISPUTED unit blocks completion (Prompt 17 owns its resolution), as
    does a NO_SHOW whose reopen/cancel decision is still pending.
    Refunds still in flight for ABSENT/NO_SHOW/CANCELLED days do not block:
    they are employer money returning, not earned obligations (Part M M3).
    Honour completed-work rewards only actual PAID work.
    """
    if job.status not in {"BOOKED", "IN_PROGRESS"}:
        return False
    if assignment.status not in {"booked", "in_progress"}:
        return False
    days = (
        (
            await session.execute(
                select(WorkDay)
                .where(WorkDay.assignment_id == assignment.id)
                .order_by(WorkDay.work_date)
            )
        )
        .scalars()
        .all()
    )
    sessions = (
        (
            await session.execute(
                select(HourlySession)
                .where(HourlySession.assignment_id == assignment.id)
                .order_by(HourlySession.scheduled_start_at)
            )
        )
        .scalars()
        .all()
    )
    if not days and not sessions:
        return False
    if any(day.status == "DISPUTED" for day in days) or any(
        row.status == "DISPUTED" for row in sessions
    ):
        return False
    # A NO_SHOW with no employer decision yet is unresolved (Prompt 15 item
    # 6: job outcomes derive when every day is PAID/ABSENT/NO_SHOW
    # *(resolved)*/CANCELLED). Completing here would strand the 24h
    # reopen/cancel decision with no live assignment — visible on
    # single-day jobs where the no-show is the only unit.
    if any(day.status == "NO_SHOW" for day in days) and await _pending_no_show_days(
        session, assignment.id
    ):
        return False
    if any(row.status == "NO_SHOW" for row in sessions) and await _pending_no_show_sessions(
        session, assignment.id
    ):
        return False
    if not all(day.status in TERMINAL_DAY_STATES for day in days):
        return False
    if not all(row.status in TERMINAL_SESSION_STATES for row in sessions):
        return False
    if any(day.status == "PAID" and day.payment_state != "SETTLED" for day in days):
        return False
    if any(row.status == "PAID" and row.payment_state != "SETTLED" for row in sessions):
        return False
    assignment_transition_for(assignment.status, "completed")
    edge = edge_for(Transition.WORK_COMPLETE, job.status)
    previous_job = job.status
    assignment.status = "completed"
    assignment.ended_at = now
    assignment.updated_at = now
    job.status = edge.to_status
    job.version = int(job.version) + 1
    job.updated_at = now
    session.raw.add(
        JobStatusEvent(
            job_id=job.id,
            from_status=previous_job,
            to_status=edge.to_status,
            actor_type="system",
            actor_id=None,
            reason="work.completed",
            occurrence_key=occurrence_key(Transition.WORK_COMPLETE, job.id, str(assignment.id)),
            created_at=now,
        )
    )
    for day in days:
        await _cancel_timers(session, day.id, now, _DAY_TIMERS, skip=running_action_type)
    await _audit(session, "work.job_completed", "job", job.id)
    paid_sessions = [row for row in sessions if row.status == "PAID"]
    if not days and paid_sessions:
        await _hourly_completion_honour(
            session,
            assignment=assignment,
            sessions=paid_sessions,
            now=now,
            settings=settings,
        )
        return True
    paid_days = [day for day in days if day.status == "PAID"]
    if paid_days:
        first_paid = paid_days[0]
        if assignment.payment_mode == "ESCROW":
            base = await _base_tranche(session, assignment.id, first_paid.id)
            reference = str(base.id) if base is not None else str(first_paid.id)
            evidence: dict[str, Any] = {
                "assignment_id": str(assignment.id),
                "completed_at": now.isoformat(),
                "payment_confirmed": True,
                "payment_mode": "ESCROW",
                "payment_reference": reference,
            }
        else:
            record = await session.scalar(
                select(ExternalPaymentRecord).where(
                    ExternalPaymentRecord.work_day_id == first_paid.id
                )
            )
            evidence = {
                "assignment_id": str(assignment.id),
                "completed_at": now.isoformat(),
                "payment_confirmed": True,
                "payment_mode": "RECORD_ONLY",
                "payment_reference": str(record.id) if record is not None else None,
                "external_payment_confirmed": True,
            }
        await _honour(
            session,
            user_id=assignment.worker_id,
            role="worker",
            event_type="completed_work",
            scope_type="assignment",
            scope_id=str(assignment.id),
            reason="completed_work",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=settings,
            evidence=evidence,
        )
        await _honour(
            session,
            user_id=assignment.employer_id,
            role="employer",
            event_type="completed_work",
            scope_type="assignment",
            scope_id=str(assignment.id),
            reason="completed_work",
            actor_type="system",
            actor_id=None,
            now=now,
            settings=settings,
            evidence=evidence,
        )
        if await _employer_on_time_ok(session, assignment, days):
            await _honour(
                session,
                user_id=assignment.employer_id,
                role="employer",
                event_type="employer_on_time",
                scope_type="assignment",
                scope_id=str(assignment.id),
                reason="employer_on_time",
                actor_type="system",
                actor_id=None,
                now=now,
                settings=settings,
                evidence={
                    "assignment_id": str(assignment.id),
                    "payment_mode": assignment.payment_mode,
                    "funding_on_time": True if assignment.payment_mode == "ESCROW" else None,
                    "approval_on_time": True,
                    "payment_on_time": True,
                },
            )
    return True


__all__ = [
    "approve_day",
    "confirm_arrival",
    "create_wage_proposal",
    "decide_no_show",
    "declare_no_show",
    "expire_wage_proposal",
    "mark_absent",
    "maybe_complete_job",
    "no_show_cutoff",
    "on_external_settled",
    "on_topup_funded",
    "on_unit_payment_settled",
    "record_arrival",
    "record_finish",
    "report_no_show",
    "request_early_finish",
    "respond_early_finish",
    "respond_wage_proposal",
    "schedule_activation",
]
