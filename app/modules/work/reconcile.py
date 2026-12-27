"""Existing-booking timer reconciliation (Prompt 15 targeted correction).

Internal operator command: :func:`reconcile_work_timers` sweeps daily units
whose activation timers may be missing (for example bookings made before a
scheduler incident) and schedules only the missing, still-applicable timers,
using the original snapshot-derived deadlines. It is deliberately narrow:

* only pre-finish daily shifts (``SCHEDULED`` / ``WORKER_ARRIVED`` /
  ``ARRIVAL_CONFIRMED``) on live bookings are eligible; ``UNFUNDED`` and
  waiting-funding ESCROW days keep their existing restrictions and terminal
  history is never rewritten;
* a timer that already exists with the correct deadline is left untouched,
  and an existing-but-wrong or terminal timer is surfaced as review-required
  rather than silently moved or resurrected (no new generations here);
* a missing timer whose deadline has already passed is review-required:
  reconciliation never invents attendance, declares fault, penalizes
  retroactively, manufactures confirmation, or initiates any money movement;
* every day is re-locked (job → assignment → work day) and revalidated
  inside the batch transaction before anything is scheduled, batches commit
  independently, and re-runs are idempotent (already-correct timers simply
  recount as unchanged), so the sweep is restart-safe.

Counts: ``inspected``/``skipped``/``review_required`` are per work day;
``scheduled``/``unchanged`` are per timer. In dry-run mode ``scheduled``
counts the timers that *would* be created and nothing is written.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import select

from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.trust_ops import AuditLog, ScheduledAction
from app.db.models.work import WorkDay
from app.modules.honour.events import (
    no_show_cutoff,
    no_show_policy_seconds,
    no_show_reminder_at,
)
from app.modules.scheduler import service as scheduler
from app.modules.scheduler.contracts import ActionConflictError
from app.modules.work.lifecycle import _base_tranche, _setting
from app.modules.work.repository import lock_work_chain

_ELIGIBLE_DAY_STATES: frozenset[str] = frozenset(
    {"SCHEDULED", "WORKER_ARRIVED", "ARRIVAL_CONFIRMED"}
)
_CANDIDATE_DAY_STATES: frozenset[str] = _ELIGIBLE_DAY_STATES | {"UNFUNDED"}
_LIVE_ASSIGNMENT_STATES: frozenset[str] = frozenset({"booked", "in_progress"})
_ACTIVE_ACTION_STATES: frozenset[str] = frozenset({"pending", "running"})
_MAX_BATCH_SIZE: int = 1000


@dataclass(frozen=True, slots=True)
class TimerReconciliationReport:
    """Observable outcome of one reconciliation batch."""

    inspected: int
    scheduled: int
    unchanged: int
    skipped: int
    review_required: int
    review_day_ids: tuple[uuid.UUID, ...]
    next_cursor: tuple[dt.datetime, uuid.UUID] | None
    dry_run: bool


def _applicable_timers(
    day: WorkDay,
    assignment: BookingAssignment,
    *,
    escalation_seconds: int,
    auto_confirm_seconds: int,
) -> list[tuple[str, dt.datetime]] | None:
    """The activation-family deadlines applicable to the day's current state.

    ``None`` signals a structurally inconsistent day (arrived without an
    arrival instant) that must go to operator review untouched.
    """
    declare_seconds, reminder_seconds = no_show_policy_seconds(assignment.terms_snapshot)
    cutoff = no_show_cutoff(day.scheduled_start_at, day.scheduled_end_at, declare_seconds)
    timers: list[tuple[str, dt.datetime]] = []
    if day.status == "SCHEDULED":
        timers.append(
            (
                "NO_SHOW_REMINDER",
                no_show_reminder_at(day.scheduled_start_at, cutoff, reminder_seconds),
            )
        )
        timers.append(("NO_SHOW_DECLARE", cutoff))
    elif day.status == "WORKER_ARRIVED":
        if day.worker_arrived_at is None:
            return None
        timers.append(
            (
                "ARRIVAL_AUTO_CONFIRM",
                day.worker_arrived_at + dt.timedelta(seconds=auto_confirm_seconds),
            )
        )
    timers.append(("WORK_FINISH_REMINDER", day.scheduled_end_at))
    timers.append(
        (
            "WORK_COMPLETION_OVERDUE",
            day.scheduled_end_at + dt.timedelta(seconds=escalation_seconds),
        )
    )
    return timers


async def _latest_action(
    session: TransactionSession, action_type: str, day_id: uuid.UUID
) -> ScheduledAction | None:
    return cast(
        ScheduledAction | None,
        (
            await session.execute(
                select(ScheduledAction)
                .where(
                    ScheduledAction.action_type == action_type,
                    ScheduledAction.entity_type == "work_unit",
                    ScheduledAction.entity_id == day_id,
                )
                .order_by(ScheduledAction.generation.desc(), ScheduledAction.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none(),
    )


async def _is_eligible(
    session: TransactionSession, assignment: BookingAssignment, day: WorkDay
) -> bool:
    """Live eligibility under the chain lock; funding restrictions preserved."""
    if assignment.status not in _LIVE_ASSIGNMENT_STATES:
        return False
    if day.status not in _ELIGIBLE_DAY_STATES:
        return False
    if assignment.payment_mode == "ESCROW" and day.status == "SCHEDULED":
        # A waiting-funding ESCROW shift earns its timers at funding
        # activation, exactly as in the ordinary flow.
        tranche = await _base_tranche(session, assignment.id, day.id)
        if tranche is None or tranche.funded_at is None:
            return False
    return True


async def reconcile_work_timers(
    sessions: Any,
    *,
    now: dt.datetime,
    settings: Any = None,
    batch_size: int = 100,
    cursor: tuple[dt.datetime, uuid.UUID] | None = None,
    dry_run: bool = False,
) -> TimerReconciliationReport:
    """Schedule missing applicable activation timers for existing bookings.

    One batch is processed per call (keyset-ordered by scheduled start), in
    a single transaction unless ``dry_run`` (which writes nothing). Pass the
    returned ``next_cursor`` to continue a sweep after a restart; completed
    batches recount as unchanged on replay.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (UTC)")
    if not 1 <= batch_size <= _MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be within 1..{_MAX_BATCH_SIZE}")
    escalation_seconds = int(await _setting(settings, "WORK_COMPLETION_ESCALATION_SECONDS"))
    auto_confirm_seconds = int(await _setting(settings, "ARRIVAL_AUTO_CONFIRM_SECONDS"))

    inspected = scheduled = unchanged = skipped = review_required = 0
    review_day_ids: list[uuid.UUID] = []
    next_cursor: tuple[dt.datetime, uuid.UUID] | None = None

    async with UnitOfWork(sessions) as uow:
        session = uow.session
        stmt = (
            select(WorkDay.scheduled_start_at, WorkDay.id)
            .join(BookingAssignment, BookingAssignment.id == WorkDay.assignment_id)
            .where(
                BookingAssignment.status.in_(sorted(_LIVE_ASSIGNMENT_STATES)),
                WorkDay.status.in_(sorted(_CANDIDATE_DAY_STATES)),
            )
            .order_by(WorkDay.scheduled_start_at, WorkDay.id)
            .limit(batch_size + 1)
        )
        if cursor is not None:
            stmt = stmt.where(
                (WorkDay.scheduled_start_at > cursor[0])
                | ((WorkDay.scheduled_start_at == cursor[0]) & (WorkDay.id > cursor[1]))
            )
        rows = (await session.execute(stmt)).all()
        page = rows[:batch_size]
        if len(rows) > batch_size and page:
            next_cursor = (page[-1][0], page[-1][1])

        for _start_at, day_id in page:
            _job, assignment, day = await lock_work_chain(session, day_id)
            inspected += 1
            if not await _is_eligible(session, assignment, day):
                skipped += 1
                continue
            timers = _applicable_timers(
                day,
                assignment,
                escalation_seconds=escalation_seconds,
                auto_confirm_seconds=auto_confirm_seconds,
            )
            review = timers is None
            for action_type, deadline in timers or []:
                existing = await _latest_action(session, action_type, day.id)
                if existing is None:
                    if deadline <= now:
                        review = True
                        continue
                    if dry_run:
                        scheduled += 1
                        continue
                    try:
                        result = await scheduler.schedule(
                            session,
                            action_type=action_type,
                            entity_type="work_unit",
                            entity_id=day.id,
                            run_at=deadline,
                        )
                    except ActionConflictError:
                        review = True
                        continue
                    if result.created:
                        scheduled += 1
                        session.raw.add(
                            AuditLog(
                                actor_type="system",
                                actor_id=None,
                                action="work.timer_reconciled",
                                entity_type="work_day",
                                entity_id=day.id,
                                after={
                                    "scheduled_action_type": action_type,
                                    "run_at": deadline.isoformat(),
                                },
                            )
                        )
                    else:
                        unchanged += 1
                elif existing.status in _ACTIVE_ACTION_STATES:
                    if existing.run_at == deadline:
                        unchanged += 1
                    else:
                        # Wrong deadline (e.g. pre-snapshot live-setting
                        # materialization): surface, never silently move.
                        review = True
                else:
                    # Terminal history stays terminal; no resurrection here.
                    review = True
            if review:
                review_required += 1
                review_day_ids.append(day.id)

    return TimerReconciliationReport(
        inspected=inspected,
        scheduled=scheduled,
        unchanged=unchanged,
        skipped=skipped,
        review_required=review_required,
        review_day_ids=tuple(review_day_ids),
        next_cursor=next_cursor,
        dry_run=dry_run,
    )


__all__ = [
    "TimerReconciliationReport",
    "reconcile_work_timers",
]
