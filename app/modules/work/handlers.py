"""Prompt 15 Mode A scheduler handlers; business locks precede the fence.

Every handler follows the binding order: lock job → assignment → work unit
(→ tranche/record/proposal), then ``ctx.fence()``, then revalidate the live
deadline and state, then run the shared lifecycle transition inside the
caller's transaction. A stale or superseded claim therefore rolls back
instead of committing, and HTTP/scheduler paths share one state machine.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import NotFound
from app.db.models.disputes import Dispute
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import ExternalPaymentRecord
from app.db.models.trust_ops import AuditLog, OutboxEvent
from app.db.models.work import HourlySession, WageProposal, WorkDay, WorkDayEvent
from app.modules.honour.events import (
    no_show_cutoff,
    no_show_policy_seconds,
    no_show_reminder_at,
)
from app.modules.payments.funding import admin_alert
from app.modules.reference.settings_registry import BY_KEY
from app.modules.scheduler.contracts import HandlerContext, HandlerResult
from app.modules.work import hourly_lifecycle, lifecycle
from app.modules.work.hourly import CLOCK_OUT_OVERDUE_HOURS
from app.modules.work.repository import lock_hourly_chain, lock_proposal_chain, lock_work_chain
from app.modules.work.state import PRE_FINISH_DAY_STATES

_OPEN_DISPUTE_STATUSES: tuple[str, ...] = ("OPEN", "AWAITING_RESPONSE", "UNDER_REVIEW", "ESCALATED")


class _Defaults:
    async def get(self, key: str) -> Any:
        return BY_KEY[key].default


def _settings(ctx: HandlerContext) -> Any:
    return ctx.settings if callable(getattr(ctx.settings, "get", None)) else _Defaults()


async def _setting(ctx: HandlerContext, key: str) -> Any:
    return await _settings(ctx).get(key)


async def _audit(
    session: Any,
    action: str,
    entity_id: uuid.UUID,
    *,
    entity_type: str = "work_day",
    after: dict[str, Any] | None = None,
) -> None:
    """D-11: the audited entity type is always the real one.

    An hourly timer must never record ``work_day`` for a session id; that would
    make the audit trail lie about which work unit changed.
    """
    session.raw.add(
        AuditLog(
            actor_type="system",
            actor_id=None,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            after=after,
        )
    )


async def _notify_unit(
    session: Any,
    event_type: str,
    entity_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    now: dt.datetime,
    suffix: str,
    aggregate_type: str = "hourly_session",
) -> None:
    key = f"{event_type}:{entity_id}:{user_id}:{suffix}"
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=entity_id,
            payload={"user_id": str(user_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )


async def _notify_external(
    session: Any,
    record_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    now: dt.datetime,
    suffix: str,
) -> None:
    key = f"external_payment.due:{record_id}:{user_id}:{suffix}"
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type="external_payment.due",
            aggregate_type="external_payment_record",
            aggregate_id=record_id,
            payload={"user_id": str(user_id), "update_kind": "due"},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )


async def _locked_hourly(
    ctx: HandlerContext,
) -> tuple[Job, BookingAssignment, HourlySession] | None:
    """Peek first, then lock the hourly chain with the business locks.

    A ``work_unit`` claim can address either kind of unit (an hourly session is
    a work unit), so the dispatch is decided by what the id actually is — never
    by guessing from the action type. Non-hourly ids return ``None`` without
    taking any lock or fence so the daily path stays byte-identical.
    """
    hourly_id: uuid.UUID | None = await ctx.session.scalar(
        select(HourlySession.id).where(HourlySession.id == ctx.claim.entity_id)
    )
    if hourly_id is None:
        return None
    try:
        job, assignment, hourly = await lock_hourly_chain(ctx.session, hourly_id)
    except NotFound:
        await ctx.fence()
        return None
    await ctx.fence()
    return job, assignment, hourly


async def _locked_day(
    ctx: HandlerContext,
) -> tuple[Job, BookingAssignment, WorkDay] | None:
    try:
        job, assignment, day = await lock_work_chain(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return None
    await ctx.fence()
    return job, assignment, day


async def arrival_auto_confirm(ctx: HandlerContext) -> HandlerResult:
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    job, assignment, day = locked
    now = ctx.clock.now()
    if day.status != "WORKER_ARRIVED" or day.worker_arrived_at is None:
        return ctx.noop("state_moved_on")
    seconds = int(await _setting(ctx, "ARRIVAL_AUTO_CONFIRM_SECONDS"))
    if now < day.worker_arrived_at + dt.timedelta(seconds=seconds):
        return ctx.noop("deadline_not_reached")
    await lifecycle.confirm_arrival(
        ctx.session,
        job,
        assignment,
        day,
        actor_kind="system",
        actor_id=None,
        now=now,
    )
    return ctx.done(status="ARRIVAL_CONFIRMED")


async def no_show_reminder(ctx: HandlerContext) -> HandlerResult:
    hourly_locked = await _locked_hourly(ctx)
    if hourly_locked is not None:
        _h_job, h_assignment, hourly = hourly_locked
        now = ctx.clock.now()
        if hourly.status not in {"SCHEDULED", "ON_THE_WAY"} or hourly.clock_in_at is not None:
            return ctx.noop("state_moved_on")
        declare_seconds, reminder_seconds = no_show_policy_seconds(h_assignment.terms_snapshot)
        cutoff = no_show_cutoff(hourly.scheduled_start_at, hourly.scheduled_end_at, declare_seconds)
        if now < no_show_reminder_at(hourly.scheduled_start_at, cutoff, reminder_seconds):
            return ctx.noop("deadline_not_reached")
        for user_id in (h_assignment.employer_id, h_assignment.worker_id):
            await _notify_unit(
                ctx.session,
                "work.no_show_reminder",
                hourly.id,
                user_id,
                now=now,
                suffix="v1",
            )
        await _audit(ctx.session, "work.no_show_reminder", hourly.id, entity_type="hourly_session")
        return ctx.done(reminded=True)
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    _job, assignment, day = locked
    now = ctx.clock.now()
    if day.status != "SCHEDULED" or day.worker_arrived_at is not None:
        return ctx.noop("state_moved_on")
    # Immutable booking policy, never the live setting: a later operator
    # change must not move an accepted booking's reminder.
    declare_seconds, reminder_seconds = no_show_policy_seconds(assignment.terms_snapshot)
    cutoff = no_show_cutoff(day.scheduled_start_at, day.scheduled_end_at, declare_seconds)
    reminder_at = no_show_reminder_at(day.scheduled_start_at, cutoff, reminder_seconds)
    if now < reminder_at:
        return ctx.noop("deadline_not_reached")
    for user_id in (assignment.employer_id, assignment.worker_id):
        key = f"work.no_show_reminder:{day.id}:{user_id}:v1"
        await ctx.session.execute(
            insert(OutboxEvent)
            .values(
                event_key=key,
                event_type="work.no_show_reminder",
                aggregate_type="work_day",
                aggregate_id=day.id,
                payload={"user_id": str(user_id)},
                next_attempt_at=now,
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        )
    await _audit(ctx.session, "work.no_show_reminder", day.id)
    return ctx.done(reminded=True)


async def no_show_declare(ctx: HandlerContext) -> HandlerResult:
    """Declare a verified no-show for either work-unit kind at its cutoff.

    Prompt 16 D-7/D-10: an hourly session is a work unit too, so the same
    canonical timer declares its no-show, refunds the principal, records
    Honour and arms the employer decision window.
    """
    hourly_id = await ctx.session.scalar(
        select(HourlySession.id).where(HourlySession.id == ctx.claim.entity_id)
    )
    if hourly_id is not None:
        try:
            job, _assignment, hourly = await lock_hourly_chain(ctx.session, hourly_id)
        except NotFound:
            await ctx.fence()
            return ctx.noop("session_missing")
        await ctx.fence()
        now = ctx.clock.now()
        if hourly.clock_in_at is not None:
            return ctx.noop("arrival_recorded")
        if hourly.status not in {"SCHEDULED", "ON_THE_WAY"}:
            return ctx.noop("state_moved_on")
        declare_seconds, _reminder_seconds = no_show_policy_seconds(
            _assignment.terms_snapshot or {}
        )
        assignment = _assignment
        if now < no_show_cutoff(
            hourly.scheduled_start_at,
            hourly.scheduled_end_at,
            declare_seconds,
        ):
            return ctx.noop("deadline_not_reached")
        await hourly_lifecycle.declare_no_show(
            ctx.session,
            session_id=hourly.id,
            actor_id=None,
            actor_type="system",
            now=now,
            settings=_settings(ctx),
        )
        return ctx.done(status=hourly.status)
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    job, assignment, day = locked
    now = ctx.clock.now()
    if day.worker_arrived_at is not None:
        return ctx.noop("arrival_recorded")
    if day.status != "SCHEDULED":
        return ctx.noop("state_moved_on")
    declare_seconds, _reminder_seconds = no_show_policy_seconds(assignment.terms_snapshot)
    if now < no_show_cutoff(day.scheduled_start_at, day.scheduled_end_at, declare_seconds):
        return ctx.noop("deadline_not_reached")
    await lifecycle.declare_no_show(
        ctx.session,
        job,
        assignment,
        day,
        actor_kind="system",
        actor_id=None,
        now=now,
        settings=_settings(ctx),
    )
    return ctx.done(status=day.status)


async def approval_reminder(ctx: HandlerContext) -> HandlerResult:
    hours = 12 if ctx.claim.action_type == "APPROVAL_REMINDER_12H" else 22
    hourly_locked = await _locked_hourly(ctx)
    if hourly_locked is not None:
        _h_job, h_assignment, hourly = hourly_locked
        now = ctx.clock.now()
        if hourly.status != "CLOCKED_OUT" or hourly.clock_out_at is None:
            return ctx.noop("state_moved_on")
        if now < hourly.clock_out_at + dt.timedelta(hours=hours):
            return ctx.noop("deadline_not_reached")
        await _notify_unit(
            ctx.session,
            "work.approval_reminder",
            hourly.id,
            h_assignment.employer_id,
            now=now,
            suffix=ctx.claim.action_type,
        )
        await _audit(ctx.session, "work.approval_reminder", hourly.id, entity_type="hourly_session")
        return ctx.done(reminded=True)
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    _job, assignment, day = locked
    now = ctx.clock.now()
    if day.status != "WORK_FINISHED" or day.work_finished_at is None:
        return ctx.noop("state_moved_on")
    hours = 12 if ctx.claim.action_type == "APPROVAL_REMINDER_12H" else 22
    if now < day.work_finished_at + dt.timedelta(hours=hours):
        return ctx.noop("deadline_not_reached")
    key = f"work.approval_reminder:{day.id}:{assignment.employer_id}:{ctx.claim.action_type}"
    await ctx.session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type="work.approval_reminder",
            aggregate_type="work_day",
            aggregate_id=day.id,
            payload={"user_id": str(assignment.employer_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )
    await _audit(ctx.session, "work.approval_reminder", day.id, after={"stage_hours": hours})
    return ctx.done(reminded=True)


async def _has_open_dispute(session: Any, day_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(Dispute.id).where(
            Dispute.scope_type == "work_day",
            Dispute.work_day_id == day_id,
            Dispute.kind == "FINANCIAL",
            Dispute.status.in_(_OPEN_DISPUTE_STATUSES),
        )
    )
    return found is not None


async def auto_approve(ctx: HandlerContext) -> HandlerResult:
    hourly_locked = await _locked_hourly(ctx)
    if hourly_locked is not None:
        _h_job, _h_assignment, hourly = hourly_locked
        now = ctx.clock.now()
        if hourly.status != "CLOCKED_OUT" or hourly.clock_out_at is None:
            return ctx.noop("state_moved_on")
        window = int(await _setting(ctx, "APPROVAL_WINDOW_SECONDS"))
        if now < hourly.clock_out_at + dt.timedelta(seconds=window):
            return ctx.noop("deadline_not_reached")
        from app.modules.work import hourly_lifecycle as _hourly_lifecycle

        if await _hourly_lifecycle._has_open_financial_dispute(ctx.session, hourly.id):
            return ctx.noop("dispute_open")
        await _hourly_lifecycle.approve(
            ctx.session,
            session_id=hourly.id,
            actor_id=None,
            actor_type="system",
            now=now,
            settings=_settings(ctx),
            running_action_type=ctx.claim.action_type,
        )
        return ctx.done(status=hourly.status)
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    job, assignment, day = locked
    now = ctx.clock.now()
    if day.status != "WORK_FINISHED" or day.work_finished_at is None:
        return ctx.noop("state_moved_on")
    window = int(await _setting(ctx, "APPROVAL_WINDOW_SECONDS"))
    if now < day.work_finished_at + dt.timedelta(seconds=window):
        return ctx.noop("deadline_not_reached")
    if await _has_open_dispute(ctx.session, day.id):
        return ctx.noop("dispute_open")
    await lifecycle.approve_day(
        ctx.session,
        job,
        assignment,
        day,
        actor_kind="system",
        actor_id=None,
        now=now,
        settings=_settings(ctx),
        # The executing timer is completed by the scheduler, never cancelled by
        # the approval it performs (D-16-I).
        running_action_type=ctx.claim.action_type,
    )
    return ctx.done(status=day.status)


async def _hourly_session_id_for_proposal(
    ctx: HandlerContext, proposal_id: uuid.UUID
) -> uuid.UUID | None:
    value: uuid.UUID | None = await ctx.session.scalar(
        select(WageProposal.session_id).where(WageProposal.id == proposal_id)
    )
    return value


async def wage_proposal_expire(ctx: HandlerContext) -> HandlerResult:
    """Single durable writer of the EXPIRED transition for both unit kinds.

    Prompt 16 D-15: the HTTP response path refuses an expired proposal without
    mutating, so this timer is the only writer and the EXPIRED fact can never be
    lost to a rollback caused by raising after the write.
    """
    session_id = await _hourly_session_id_for_proposal(ctx, ctx.claim.entity_id)
    if session_id is not None:
        try:
            _job, assignment, hourly = await lock_hourly_chain(ctx.session, session_id)
        except NotFound:
            await ctx.fence()
            return ctx.noop("session_missing")
        proposal = await ctx.session.scalar(
            select(WageProposal).where(WageProposal.id == ctx.claim.entity_id).with_for_update()
        )
        await ctx.fence()
        now = ctx.clock.now()
        if proposal is None or proposal.status != "PENDING":
            return ctx.noop("state_moved_on")
        if proposal.expires_at is not None and now < proposal.expires_at:
            return ctx.noop("deadline_not_reached")
        proposal.status = "EXPIRED"
        proposal.updated_at = now
        for user_id in (assignment.employer_id, assignment.worker_id):
            await _notify_unit(
                ctx.session,
                "work.wage_proposal_decided",
                proposal.id,
                user_id,
                now=now,
                suffix="expired",
                aggregate_type="wage_proposal",
            )
        await _audit(
            ctx.session,
            "work.hourly_wage_proposal_expired",
            hourly.id,
            entity_type="hourly_session",
        )
        return ctx.done(status="EXPIRED")
    try:
        job, assignment, day, proposal = await lock_proposal_chain(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return ctx.noop("proposal_missing")
    await ctx.fence()
    now = ctx.clock.now()
    if proposal.status != "PENDING":
        return ctx.noop("state_moved_on")
    if proposal.expires_at is not None and now < proposal.expires_at:
        return ctx.noop("deadline_not_reached")
    await lifecycle.expire_wage_proposal(ctx.session, job, assignment, day, proposal, now=now)
    return ctx.done(status="EXPIRED")


async def work_finish_reminder(ctx: HandlerContext) -> HandlerResult:
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    _job, _assignment, day = locked
    now = ctx.clock.now()
    if day.status not in PRE_FINISH_DAY_STATES or day.status == "UNFUNDED":
        return ctx.noop("state_moved_on")
    if day.work_finished_at is not None:
        return ctx.noop("state_moved_on")
    if now < day.scheduled_end_at:
        return ctx.noop("deadline_not_reached")
    await admin_alert(
        ctx.session,
        event="work_completion_missing",
        entity_id=day.id,
        now=now,
        details={"code": "finish_reminder", "assignment_id": str(day.assignment_id)},
    )
    await _audit(ctx.session, "work.finish_reminder", day.id)
    return ctx.done(reminded=True)


async def work_completion_overdue(ctx: HandlerContext) -> HandlerResult:
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    _job, _assignment, day = locked
    now = ctx.clock.now()
    if day.status not in PRE_FINISH_DAY_STATES or day.status == "UNFUNDED":
        return ctx.noop("state_moved_on")
    if day.work_finished_at is not None:
        return ctx.noop("state_moved_on")
    seconds = int(await _setting(ctx, "WORK_COMPLETION_ESCALATION_SECONDS"))
    if now < day.scheduled_end_at + dt.timedelta(seconds=seconds):
        return ctx.noop("deadline_not_reached")
    if not day.response_overdue:
        day.response_overdue = True
        day.updated_at = now
    existing = await ctx.session.scalar(
        select(WorkDayEvent.id).where(WorkDayEvent.event_key == f"completion-overdue:{day.id}")
    )
    if existing is None:
        ctx.session.raw.add(
            WorkDayEvent(
                work_day_id=day.id,
                assignment_id=day.assignment_id,
                event_key=f"completion-overdue:{day.id}",
                before_status=day.status,
                after_status=day.status,
                actor_type="system",
                actor_id=None,
                reason="work.completion_overdue",
                created_at=now,
            )
        )
    await admin_alert(
        ctx.session,
        event="work_completion_overdue",
        entity_id=day.id,
        now=now,
        details={"code": "completion_overdue", "assignment_id": str(day.assignment_id)},
    )
    await _audit(ctx.session, "work.completion_overdue", day.id)
    return ctx.done(status="OVERDUE")


async def no_show_decision_expire(ctx: HandlerContext) -> HandlerResult:
    hourly_id = await ctx.session.scalar(
        select(HourlySession.id).where(HourlySession.id == ctx.claim.entity_id)
    )
    if hourly_id is not None:
        try:
            _job, _assignment, hourly = await lock_hourly_chain(ctx.session, hourly_id)
        except NotFound:
            await ctx.fence()
            return ctx.noop("session_missing")
        await ctx.fence()
        now = ctx.clock.now()
        if hourly.status != "NO_SHOW" or hourly.no_show_declared_at is None:
            return ctx.noop("state_moved_on")
        seconds = int(await _setting(ctx, "NO_SHOW_EMPLOYER_DECISION_SECONDS"))
        if now < hourly.no_show_declared_at + dt.timedelta(seconds=seconds):
            return ctx.noop("deadline_not_reached")
        await hourly_lifecycle.resolve_no_show_decision(
            ctx.session,
            session_id=hourly.id,
            decision="expire",
            now=now,
            settings=_settings(ctx),
        )
        return ctx.done(status="NO_SHOW")
    locked = await _locked_day(ctx)
    if locked is None:
        return ctx.noop("work_unit_missing")
    job, assignment, day = locked
    now = ctx.clock.now()
    if day.status != "NO_SHOW" or day.no_show_declared_at is None:
        return ctx.noop("state_moved_on")
    decided = await ctx.session.scalar(
        select(WorkDayEvent.id).where(
            WorkDayEvent.work_day_id == day.id,
            WorkDayEvent.event_key.like(f"noshow-decision:{day.id}:%"),
        )
    )
    if decided is not None:
        return ctx.noop("state_moved_on")
    seconds = int(await _setting(ctx, "NO_SHOW_EMPLOYER_DECISION_SECONDS"))
    if now < day.no_show_declared_at + dt.timedelta(seconds=seconds):
        return ctx.noop("deadline_not_reached")
    await lifecycle.decide_no_show(
        ctx.session,
        job,
        assignment,
        decision="reopen",
        actor_kind="system",
        actor_id=None,
        now=now,
        settings=_settings(ctx),
    )
    return ctx.done(decision="reopen")


async def _locked_external_record(
    ctx: HandlerContext,
) -> tuple[Job, BookingAssignment, ExternalPaymentRecord, dt.datetime | None] | None:
    peek = (
        await ctx.session.execute(
            select(
                ExternalPaymentRecord.assignment_id,
                ExternalPaymentRecord.work_day_id,
                ExternalPaymentRecord.session_id,
            ).where(ExternalPaymentRecord.id == ctx.claim.entity_id)
        )
    ).one_or_none()
    if peek is None:
        await ctx.fence()
        return None
    job_peek = await ctx.session.scalar(
        select(BookingAssignment.job_id).where(BookingAssignment.id == peek.assignment_id)
    )
    if job_peek is None:
        await ctx.fence()
        return None
    job = await ctx.session.scalar(select(Job).where(Job.id == job_peek).with_for_update())
    assignment = await ctx.session.scalar(
        select(BookingAssignment)
        .where(BookingAssignment.id == peek.assignment_id)
        .with_for_update()
    )
    if job is None or assignment is None:
        await ctx.fence()
        return None
    record = await ctx.session.scalar(
        select(ExternalPaymentRecord)
        .where(ExternalPaymentRecord.id == ctx.claim.entity_id)
        .with_for_update()
    )
    if record is None:
        await ctx.fence()
        return None
    approved_at: dt.datetime | None = None
    if peek.work_day_id is not None:
        unit = await ctx.session.scalar(
            select(WorkDay.approved_at).where(WorkDay.id == peek.work_day_id)
        )
        approved_at = unit
    elif peek.session_id is not None:
        approved_at = await ctx.session.scalar(
            select(HourlySession.approved_at).where(HourlySession.id == peek.session_id)
        )
    await ctx.fence()
    return job, assignment, record, approved_at


async def external_payment_reminder(ctx: HandlerContext) -> HandlerResult:
    locked = await _locked_external_record(ctx)
    if locked is None:
        return ctx.noop("record_missing")
    _job, assignment, record, approved_at = locked
    now = ctx.clock.now()
    if record.state not in {"OUTSTANDING", "PARTIALLY_PAID"}:
        return ctx.noop("state_moved_on")
    if approved_at is None or now < approved_at + dt.timedelta(hours=24):
        return ctx.noop("deadline_not_reached")
    for user_id in (assignment.worker_id, assignment.employer_id):
        await _notify_external(ctx.session, record.id, user_id, now=now, suffix="reminder")
    await _audit(ctx.session, "work.external_payment_reminder", record.id)
    return ctx.done(reminded=True)


async def external_payment_escalate(ctx: HandlerContext) -> HandlerResult:
    locked = await _locked_external_record(ctx)
    if locked is None:
        return ctx.noop("record_missing")
    _job, assignment, record, approved_at = locked
    now = ctx.clock.now()
    if record.state not in {"OUTSTANDING", "PARTIALLY_PAID"}:
        return ctx.noop("state_moved_on")
    if approved_at is None or now < approved_at + dt.timedelta(hours=72):
        return ctx.noop("deadline_not_reached")
    await admin_alert(
        ctx.session,
        event="external_payment_escalation",
        entity_id=record.id,
        now=now,
        details={
            "code": "external_payment_overdue",
            "assignment_id": str(assignment.id),
            "worker_id": str(assignment.worker_id),
            "employer_id": str(assignment.employer_id),
        },
    )
    await _audit(ctx.session, "work.external_payment_escalate", record.id)
    return ctx.done(escalated=True)


async def hourly_clock_out_reminder(ctx: HandlerContext) -> HandlerResult:
    session_id = ctx.claim.entity_id
    if session_id is None:
        return ctx.noop("missing_entity")
    try:
        _job, _assignment, hourly = await lock_hourly_chain(ctx.session, session_id)
    except NotFound:
        return ctx.noop("session_missing")
    await ctx.fence()
    now = ctx.clock.now()
    if hourly.status != "CLOCKED_IN" or hourly.clock_out_at is not None:
        return ctx.noop("state_moved_on")
    if now < hourly.scheduled_end_at:
        return ctx.noop("deadline_not_reached")
    await hourly_lifecycle.clock_out_reminder(ctx.session, session_id=session_id, now=now)
    await _audit(
        ctx.session, "work.hourly_clock_out_reminder", session_id, entity_type="hourly_session"
    )
    return ctx.done(reminded=True)


async def hourly_clock_out_overdue(ctx: HandlerContext) -> HandlerResult:
    session_id = ctx.claim.entity_id
    if session_id is None:
        return ctx.noop("missing_entity")
    try:
        _job, assignment, hourly = await lock_hourly_chain(ctx.session, session_id)
    except NotFound:
        return ctx.noop("session_missing")
    await ctx.fence()
    now = ctx.clock.now()
    if hourly.status != "CLOCKED_IN" or hourly.clock_out_at is not None:
        return ctx.noop("state_moved_on")
    if now < hourly.scheduled_end_at + dt.timedelta(hours=CLOCK_OUT_OVERDUE_HOURS):
        return ctx.noop("deadline_not_reached")
    await hourly_lifecycle.clock_out_overdue(ctx.session, session_id=session_id, now=now)
    await admin_alert(
        ctx.session,
        event="hourly_clock_out_overdue",
        entity_id=session_id,
        now=now,
        details={
            "code": "hourly_clock_out_overdue",
            "assignment_id": str(assignment.id),
            "worker_id": str(assignment.worker_id),
        },
    )
    await _audit(
        ctx.session, "work.hourly_clock_out_overdue", session_id, entity_type="hourly_session"
    )
    return ctx.done(escalated=True)


__all__ = [
    "approval_reminder",
    "arrival_auto_confirm",
    "auto_approve",
    "external_payment_escalate",
    "external_payment_reminder",
    "hourly_clock_out_overdue",
    "hourly_clock_out_reminder",
    "no_show_decision_expire",
    "no_show_declare",
    "no_show_reminder",
    "wage_proposal_expire",
    "work_completion_overdue",
    "work_finish_reminder",
]
