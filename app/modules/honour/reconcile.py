"""Historical honour-appeal overdue-timer reconciliation (gate §15).

Internal operator command mirroring the Prompt 15 work-timer reconciliation
(``app.modules.work.reconcile``): :func:`reconcile_appeal_timers` sweeps
honour appeals whose ``HONOUR_APPEAL_OVERDUE`` timers may be missing (for
example appeals submitted before Prompt 18 scheduled the timer atomically,
or actions lost to an incident) and restores only the missing ones at the
original deadline (``created_at + HONOUR_APPEAL_SLA_SECONDS``). It is
deliberately narrow:

* open/under-review appeals with no action row at all get their timer
  scheduled at the original deadline; a deadline already past schedules in
  the past so the alert-only handler fires on the next scheduler tick —
  reconciliation never decides an appeal, changes a score, or invents a
  decision;
* a live timer with the correct deadline is left untouched; a live timer
  with a wrong deadline, or a terminal (cancelled/done/failed) action for a
  still-open appeal, is surfaced as review-required rather than silently
  moved or resurrected (no new generations here, matching D-15-08);
* a decided appeal whose timer is still live is cancelled — the same
  cleanup ``decide_appeal`` performs atomically — restoring the intended
  terminal state without touching the decision;
* every appeal is re-locked and revalidated inside its batch transaction,
  batches commit independently, and re-runs are idempotent, so the sweep is
  cursor-resumable and restart-safe. Dry-run counts what would change and
  writes nothing.

Counts: ``inspected``/``skipped``/``unchanged``/``review_required`` are per
appeal; ``scheduled``/``past_due``/``cancelled_stale`` are per timer action.
In dry-run mode ``scheduled``/``cancelled_stale`` count the actions that
*would* be created/cancelled.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.uow import UnitOfWork
from app.modules.honour.service import SettingsReader, appeal_sla_seconds
from app.modules.scheduler import service as scheduler
from app.modules.scheduler.contracts import CancelResult

ACTION_TYPE = "HONOUR_APPEAL_OVERDUE"
_ENTITY_TYPE = "honour_appeal"
_OPEN_STATES: frozenset[str] = frozenset({"open", "under_review"})
_LIVE_ACTION_STATES: frozenset[str] = frozenset({"pending", "running"})
_MAX_BATCH_SIZE: int = 1000


@dataclass(frozen=True, slots=True)
class AppealTimerReconciliationReport:
    """Observable outcome of one reconciliation sweep."""

    inspected: int
    scheduled: int
    past_due: int
    unchanged: int
    cancelled_stale: int
    skipped: int
    review_required: int
    review_appeal_ids: tuple[uuid.UUID, ...]
    next_cursor: tuple[dt.datetime, uuid.UUID] | None
    dry_run: bool


async def reconcile_appeal_timers(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: dt.datetime,
    settings: SettingsReader | None = None,
    batch_size: int = 500,
    cursor: tuple[dt.datetime, uuid.UUID] | None = None,
    dry_run: bool = False,
) -> AppealTimerReconciliationReport:
    """Restore missing appeal-overdue timers for historical appeals.

    ``cursor`` resumes after the last ``(created_at, id)`` pair of a prior
    partial sweep; the returned ``next_cursor`` is ``None`` when the sweep
    reached the end of the table.
    """
    from app.db.models.trust_ops import AuditLog, HonourAppeal, ScheduledAction

    sla = dt.timedelta(seconds=await appeal_sla_seconds(settings))
    batch_size = max(1, min(int(batch_size), _MAX_BATCH_SIZE))
    inspected = scheduled = past_due = unchanged = cancelled_stale = skipped = 0
    review_required = 0
    review_ids: list[uuid.UUID] = []
    next_cursor: tuple[dt.datetime, uuid.UUID] | None = None

    async with UnitOfWork(sessions) as uow:
        stmt = (
            select(HonourAppeal)
            .order_by(HonourAppeal.created_at.asc(), HonourAppeal.id.asc())
            .limit(batch_size + 1)
        )
        if cursor is not None:
            stmt = stmt.where(
                (HonourAppeal.created_at > cursor[0])
                | ((HonourAppeal.created_at == cursor[0]) & (HonourAppeal.id > cursor[1]))
            )
        rows = list((await uow.session.execute(stmt)).scalars().all())
        page = rows[:batch_size]
        if len(rows) > batch_size and page:
            next_cursor = (page[-1].created_at, page[-1].id)

        for appeal in page:
            locked = await uow.session.scalar(
                select(HonourAppeal).where(HonourAppeal.id == appeal.id).with_for_update()
            )
            if locked is None:  # deleted mid-sweep: nothing to reconcile
                continue
            inspected += 1
            deadline = locked.created_at + sla
            actions = list(
                (
                    await uow.session.execute(
                        select(ScheduledAction)
                        .where(
                            ScheduledAction.action_type == ACTION_TYPE,
                            ScheduledAction.entity_id == locked.id,
                        )
                        .order_by(ScheduledAction.run_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            live = [a for a in actions if a.status in _LIVE_ACTION_STATES]
            if locked.state in _OPEN_STATES:
                if live:
                    if live[0].run_at == deadline:
                        unchanged += 1
                    else:
                        review_required += 1
                        review_ids.append(locked.id)
                elif actions:
                    # Terminal action for a still-open appeal: never
                    # resurrect silently (D-15-08 discipline).
                    review_required += 1
                    review_ids.append(locked.id)
                else:
                    is_past_due = deadline <= now
                    if is_past_due:
                        past_due += 1
                    if dry_run:
                        scheduled += 1
                    else:
                        result = await scheduler.schedule(
                            uow.session,
                            action_type=ACTION_TYPE,
                            entity_type=_ENTITY_TYPE,
                            entity_id=locked.id,
                            run_at=deadline,
                        )
                        if result.created:
                            scheduled += 1
                            uow.session.raw.add(
                                AuditLog(
                                    actor_type="system",
                                    actor_id=None,
                                    action="honour.appeal_timer_reconciled",
                                    entity_type="honour_appeal",
                                    entity_id=locked.id,
                                    created_at=now,
                                    reason="appeal_timer_reconciliation",
                                    after={
                                        "scheduled_action_type": ACTION_TYPE,
                                        "run_at": deadline.isoformat(),
                                        "past_due": is_past_due,
                                    },
                                )
                            )
                        else:
                            unchanged += 1
            else:
                # Decided appeal: a live timer is stale (decide cancels
                # it); cancel to restore the intended terminal state.
                if not live:
                    skipped += 1
                elif dry_run:
                    cancelled_stale += 1
                else:
                    try:
                        outcome = await scheduler.cancel(
                            uow.session,
                            action_type=ACTION_TYPE,
                            entity_id=locked.id,
                            reason="appeal_reconcile_stale_timer",
                            now=now,
                        )
                    except scheduler.InvalidActionStateError as exc:
                        if exc.details.get("reason") != "no_such_action":
                            raise
                        outcome = CancelResult.ALREADY_CANCELLED
                    if outcome == CancelResult.CANCELLED:
                        cancelled_stale += 1
                        uow.session.raw.add(
                            AuditLog(
                                actor_type="system",
                                actor_id=None,
                                action="honour.appeal_timer_reconciled",
                                entity_type="honour_appeal",
                                entity_id=locked.id,
                                created_at=now,
                                reason="appeal_timer_reconciliation",
                                after={"cancelled_stale": True},
                            )
                        )
                    elif outcome == CancelResult.ALREADY_CANCELLED:
                        unchanged += 1
                    else:
                        review_required += 1
                        review_ids.append(locked.id)

    return AppealTimerReconciliationReport(
        inspected=inspected,
        scheduled=scheduled,
        past_due=past_due,
        unchanged=unchanged,
        cancelled_stale=cancelled_stale,
        skipped=skipped,
        review_required=review_required,
        review_appeal_ids=tuple(review_ids),
        next_cursor=next_cursor,
        dry_run=dry_run,
    )


__all__ = ["ACTION_TYPE", "AppealTimerReconciliationReport", "reconcile_appeal_timers"]
