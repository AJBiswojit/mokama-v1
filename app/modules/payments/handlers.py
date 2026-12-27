"""Prompt 14 transactional timer handlers; business locks precede action fence."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import NotFound
from app.db.models.jobs import BookingAssignment, BookingReservation, JobStatusEvent
from app.db.models.payments import (
    EscrowTranche,
    FundingOrder,
    PaymentCapture,
    PaymentOperation,
    ProviderCall,
)
from app.db.models.trust_ops import OutboxEvent
from app.db.models.work import WorkDay, WorkDayEvent
from app.modules.jobs.state import JobActorKind, Transition, edge_for, occurrence_key
from app.modules.payments.funding import (
    admin_alert,
    audit,
    base_tranches,
    cancel_action,
    lock_assignment,
    lock_tranche,
    notify,
)
from app.modules.payments.settlement import reserve
from app.modules.scheduler import service as scheduler
from app.modules.scheduler.contracts import HandlerContext, HandlerResult

IST = ZoneInfo("Asia/Kolkata")


class Defaults:
    async def get(self, key: str) -> Any:
        from app.modules.reference.settings_registry import BY_KEY

        return BY_KEY[key].default


async def _honour(
    session: Any,
    assignment: BookingAssignment,
    obligation: uuid.UUID,
    now: dt.datetime,
    settings: Any,
) -> None:
    from app.modules.honour.service import apply_event

    await apply_event(
        session,
        user_id=assignment.employer_id,
        role="employer",
        event_type="funding_missed",
        scope_type="funding_obligation",
        scope_id=str(obligation),
        reason="funding_missed",
        actor_type="system",
        actor_id=None,
        now=now,
        settings=settings or Defaults(),
        evidence={"assignment_id": str(assignment.id), "obligation_id": str(obligation)},
    )


async def _refund_captured(session: Any, tranche: EscrowTranche, now: dt.datetime) -> None:
    captures = (
        (
            await session.execute(
                select(PaymentCapture).where(
                    PaymentCapture.tranche_id == tranche.id, PaymentCapture.disposition == "APPLIED"
                )
            )
        )
        .scalars()
        .all()
    )
    from app.modules.payments.settlement import capacity

    for capture in captures:
        captured, reserved = await capacity(session, tranche.id, capture.id)
        if captured > reserved:
            await reserve(
                session,
                tranche_id=tranche.id,
                kind="REFUND",
                amount_paise=captured - reserved,
                occurrence=f"funding-expired:{capture.id}",
                actor_id=None,
                now=now,
                capture_id=capture.id,
            )


async def _release_reservations(
    session: Any, assignment: BookingAssignment, now: dt.datetime
) -> None:
    rows = (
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
    for row in rows:
        if row.slot.lower > now:
            row.active = False


async def funding_window_expire(ctx: HandlerContext) -> HandlerResult:
    try:
        job, assignment = await lock_assignment(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return ctx.noop("assignment_missing")
    await ctx.fence()
    now = ctx.clock.now()
    if assignment.status != "accepted_awaiting_funding" or now < assignment.booking_deadline:
        return ctx.noop("state_moved_on_or_deadline_not_reached")
    assignment.status = "expired"
    assignment.ended_at = now
    assignment.updated_at = now
    tranches = (
        (
            await ctx.session.execute(
                select(EscrowTranche)
                .where(EscrowTranche.assignment_id == assignment.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for tranche in tranches:
        await _refund_captured(ctx.session, tranche, now)
        if tranche.status == "PENDING_FUNDING":
            from app.modules.payments.tranches import transition

            await transition(ctx.session, tranche, "EXPIRED")
    await _release_reservations(ctx.session, assignment, now)
    from app.modules.requests.offers import first_shift_start

    target = "OPEN" if now < first_shift_start(job) else "EXPIRED"
    edge = edge_for(Transition.FUNDING_EXPIRE, job.status, target)
    job.status = edge.to_status
    job.version += 1
    job.updated_at = now
    ctx.session.raw.add(
        JobStatusEvent(
            job_id=job.id,
            from_status="ACCEPTED_AWAITING_FUNDING",
            to_status=target,
            actor_type="system",
            occurrence_key=occurrence_key(Transition.FUNDING_EXPIRE, job.id, str(assignment.id)),
            reason="funding.window_expired",
            created_at=now,
        )
    )
    await _honour(ctx.session, assignment, assignment.id, now, ctx.settings)
    await notify(
        ctx.session, "payment.funding_expired", assignment.id, assignment.employer_id, now=now
    )
    await notify(
        ctx.session, "payment.funding_expired", assignment.id, assignment.worker_id, now=now
    )
    await audit(
        ctx.session, "payment.funding_window_expired", assignment.id, after={"job_status": target}
    )
    return ctx.done(status=target)


async def funding_reminder(ctx: HandlerContext) -> HandlerResult:
    try:
        _, assignment = await lock_assignment(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return ctx.noop("assignment_missing")
    await ctx.fence()
    if (
        assignment.status != "accepted_awaiting_funding"
        or ctx.clock.now() >= assignment.booking_deadline
    ):
        return ctx.noop("state_moved_on")
    await notify(
        ctx.session,
        "payment.funding_reminder",
        assignment.id,
        assignment.employer_id,
        now=ctx.clock.now(),
    )
    return ctx.done(reminded=True)


async def order_expire(ctx: HandlerContext) -> HandlerResult:
    peek = await ctx.session.scalar(
        select(FundingOrder.tranche_id).where(FundingOrder.id == ctx.claim.entity_id)
    )
    if peek is None:
        await ctx.fence()
        return ctx.noop("order_missing")
    _, assignment, tranche = await lock_tranche(ctx.session, peek)
    order = await ctx.session.scalar(
        select(FundingOrder).where(FundingOrder.id == ctx.claim.entity_id).with_for_update()
    )
    await ctx.fence()
    if (
        order is None
        or order.status in {"CAPTURED", "CANCELLED", "EXPIRED", "FAILED"}
        or ctx.clock.now() < order.expires_at
    ):
        return ctx.noop("order_moved_on_or_deadline_not_reached")
    order.status = "EXPIRED"
    order.updated_at = ctx.clock.now()
    if tranche.status == "PENDING_FUNDING":
        from app.modules.payments.tranches import transition

        await transition(ctx.session, tranche, "EXPIRED")
    await notify(
        ctx.session,
        "payment.failed_needs_action",
        order.id,
        assignment.employer_id,
        now=ctx.clock.now(),
    )
    await audit(ctx.session, "payment.order_expired", order.id, after={"status": "EXPIRED"})
    return ctx.done(status="EXPIRED")


async def hold_warning(ctx: HandlerContext) -> HandlerResult:
    try:
        _, assignment, tranche = await lock_tranche(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return ctx.noop("tranche_missing")
    await ctx.fence()
    if (
        tranche.hold_until is None
        or tranche.status not in {"FUNDED", "ON_HOLD_DISPUTE", "PARTIALLY_RELEASED"}
        or ctx.clock.now()
        < tranche.hold_until
        - dt.timedelta(seconds=int(assignment.terms_snapshot.get("hold_warning_seconds", 86400)))
    ):
        return ctx.noop("hold_no_longer_at_risk")
    await notify(
        ctx.session,
        "payment.hold_expiry_warning",
        tranche.id,
        assignment.employer_id,
        now=ctx.clock.now(),
    )
    await admin_alert(
        ctx.session,
        event="hold_expiry_warning",
        entity_id=tranche.id,
        now=ctx.clock.now(),
        details={"hold_until": tranche.hold_until.isoformat()},
    )
    await audit(
        ctx.session,
        "payment.hold_expiry_warning",
        tranche.id,
        after={"hold_until": tranche.hold_until.isoformat(), "admin_alert": True},
    )
    await request_hold(ctx.session, tranche, ctx.clock.now())
    return ctx.done(warned=True)


async def stuck(ctx: HandlerContext) -> HandlerResult:
    try:
        _, _, tranche = await lock_tranche(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return ctx.noop("tranche_missing")
    await ctx.fence()
    if tranche.status not in {"RELEASING", "REFUNDING"}:
        return ctx.noop("state_moved_on")
    await audit(
        ctx.session,
        "payment.stuck",
        tranche.id,
        after={"status": tranche.status, "admin_alert": True},
    )
    await admin_alert(
        ctx.session,
        event="stuck_payment",
        entity_id=tranche.id,
        now=ctx.clock.now(),
        details={"status": tranche.status},
    )
    operations = (
        (
            await ctx.session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == tranche.id,
                    PaymentOperation.status.in_(("SUBMITTED", "UNKNOWN")),
                )
            )
        )
        .scalars()
        .all()
    )
    for operation in operations:
        await ctx.session.execute(
            insert(OutboxEvent)
            .values(
                event_key=f"settlement:lookup:{operation.id}:{operation.attempts}",
                event_type="escrow.settlement_requested",
                aggregate_type="payment_operation",
                aggregate_id=operation.id,
                payload={"operation_id": str(operation.id), "lookup": True},
                next_attempt_at=ctx.clock.now(),
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        )
    return ctx.done(stuck=True)


async def request_hold(session: Any, tranche: EscrowTranche, now: dt.datetime) -> None:
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == tranche.assignment_id)
    )
    if assignment is None or tranche.funded_at is None or tranche.hold_until is None:
        return
    from app.modules.payments.funding import hold_cap

    cap = await hold_cap(session, tranche, assignment)
    if cap is None:
        return
    proposed = min(
        tranche.hold_until
        + dt.timedelta(days=int(assignment.terms_snapshot.get("hold_buffer_days", 5))),
        cap,
    )
    if proposed <= tranche.hold_until:
        await admin_alert(
            session,
            event="hold_expiry_warning",
            entity_id=tranche.id,
            now=now,
            details={"code": "provider_hold_cap_reached"},
        )
        return
    key = f"hold:{tranche.id}:{proposed.isoformat()}"
    call = await session.scalar(select(ProviderCall).where(ProviderCall.idempotency_ref == key))
    if call is None:
        session.raw.add(
            ProviderCall(
                tranche_id=tranche.id,
                operation="hold",
                idempotency_ref=key,
                request={
                    "tranche_id": str(tranche.id),
                    "hold_until": proposed.isoformat(),
                    "cap_until": cap.isoformat(),
                },
                status="pending",
                attempts=0,
            )
        )
        await session.execute(
            insert(OutboxEvent)
            .values(
                event_key=key,
                event_type="escrow.hold_requested",
                aggregate_type="escrow_tranche",
                aggregate_id=tranche.id,
                payload={"tranche_id": str(tranche.id)},
                next_attempt_at=now,
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        )


async def schedule_rolling(session: Any, assignment: BookingAssignment, now: dt.datetime) -> None:
    if assignment.terms_snapshot.get("funding_plan_effective") != "per_day_tranche":
        return
    rows = await base_tranches(session, assignment, now=now)
    for tranche in rows[1:]:
        day = await session.scalar(select(WorkDay).where(WorkDay.id == tranche.work_day_id))
        if day is None:
            continue
        local = day.work_date - dt.timedelta(days=1)
        for action, key in (
            ("NEXT_DAY_FUNDING_REMINDER_18", "next_day_reminder_18"),
            ("NEXT_DAY_FUNDING_REMINDER_1930", "next_day_reminder_1930"),
        ):
            hour, minute = (int(part) for part in assignment.terms_snapshot[key].split(":"))
            due = dt.datetime.combine(local, dt.time(hour, minute), tzinfo=IST).astimezone(dt.UTC)
            await scheduler.schedule(
                session,
                action_type=action,
                entity_type="escrow_tranche",
                entity_id=tranche.id,
                run_at=due,
            )
        cutoff = day.scheduled_start_at - dt.timedelta(
            seconds=int(assignment.terms_snapshot["funding_cutoff_before_start_seconds"])
        )
        await scheduler.schedule(
            session,
            action_type="NEXT_DAY_FUNDING_EXPIRE",
            entity_type="escrow_tranche",
            entity_id=tranche.id,
            run_at=cutoff,
        )
        await scheduler.schedule(
            session,
            action_type="UNFUNDED_JOB_CANCEL",
            entity_type="escrow_tranche",
            entity_id=tranche.id,
            run_at=cutoff + dt.timedelta(hours=24),
        )


async def _mark_rolling_unfunded(
    ctx: HandlerContext,
    assignment: BookingAssignment,
    tranche: EscrowTranche,
    day: WorkDay,
    now: dt.datetime,
) -> None:
    if tranche.status == "PENDING_FUNDING":
        from app.modules.payments.tranches import transition

        await transition(ctx.session, tranche, "EXPIRED")
    if day.status == "UNFUNDED":
        return
    previous = day.status
    day.status = "UNFUNDED"
    day.updated_at = now
    ctx.session.raw.add(
        WorkDayEvent(
            work_day_id=day.id,
            assignment_id=assignment.id,
            event_key=f"rolling-unfunded:{assignment.id}:{day.id}",
            before_status=previous,
            after_status="UNFUNDED",
            actor_type="system",
            reason="rolling_funding_cutoff",
            created_at=now,
        )
    )
    await _refund_captured(ctx.session, tranche, now)
    await _honour(ctx.session, assignment, tranche.id, now, ctx.settings)
    await notify(
        ctx.session, "payment.funding_expired", tranche.id, assignment.employer_id, now=now
    )
    await notify(ctx.session, "payment.funding_expired", tranche.id, assignment.worker_id, now=now)


async def rolling(ctx: HandlerContext) -> HandlerResult:
    try:
        job, assignment, tranche = await lock_tranche(ctx.session, ctx.claim.entity_id)
    except NotFound:
        await ctx.fence()
        return ctx.noop("tranche_missing")
    await ctx.fence()
    if tranche.status != "PENDING_FUNDING" and tranche.status != "EXPIRED":
        return ctx.noop("state_moved_on")
    day = await ctx.session.scalar(select(WorkDay).where(WorkDay.id == tranche.work_day_id))
    if day is None:
        return ctx.noop("work_missing")
    now = ctx.clock.now()
    if ctx.claim.action_type.startswith("NEXT_DAY_FUNDING_REMINDER"):
        await notify(
            ctx.session,
            "payment.funding_reminder",
            tranche.id,
            assignment.employer_id,
            now=now,
            suffix=ctx.claim.action_type,
        )
        return ctx.done(reminded=True)
    if ctx.claim.action_type == "NEXT_DAY_FUNDING_EXPIRE":
        if tranche.funding_deadline is None or now < tranche.funding_deadline:
            return ctx.noop("deadline_not_reached")
        await _mark_rolling_unfunded(ctx, assignment, tranche, day, now)
        return ctx.done(status="UNFUNDED")
    if ctx.claim.action_type == "UNFUNDED_JOB_CANCEL":
        if tranche.funding_deadline is None or now < tranche.funding_deadline + dt.timedelta(
            hours=24
        ):
            return ctx.noop("deadline_not_reached")
        if day.status in {"SCHEDULED", "UNFUNDED"}:
            # The 24-hour action must not depend on a prior scheduler claim
            # having succeeded. Derive the missed obligation under the same
            # locks; replaying the cutoff remains idempotent.
            await _mark_rolling_unfunded(ctx, assignment, tranche, day, now)
        if day.status != "UNFUNDED":
            return ctx.noop("state_moved_on")
        affected = (
            (
                await ctx.session.execute(
                    select(WorkDay)
                    .where(
                        WorkDay.assignment_id == assignment.id, WorkDay.work_date >= day.work_date
                    )
                    .order_by(WorkDay.work_date)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        reservations = (
            (
                await ctx.session.execute(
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
        for unit in affected:
            if unit.status in {"SCHEDULED", "UNFUNDED"}:
                previous = unit.status
                unit.status = "CANCELLED"
                unit.updated_at = now
                ctx.session.raw.add(
                    WorkDayEvent(
                        work_day_id=unit.id,
                        assignment_id=assignment.id,
                        event_key=f"rolling-cancel:{assignment.id}:{unit.id}",
                        before_status=previous,
                        after_status="CANCELLED",
                        actor_type="system",
                        reason="rolling_funding_unresolved",
                        created_at=now,
                    )
                )
                if unit.worker_arrived_at is None:
                    for reservation in reservations:
                        if reservation.slot.lower == unit.scheduled_start_at:
                            reservation.active = False
        from app.modules.payments.settlement import capacity

        for future_tranche in (
            (
                await ctx.session.execute(
                    select(EscrowTranche)
                    .where(
                        EscrowTranche.assignment_id == assignment.id,
                        EscrowTranche.work_day_id.in_([unit.id for unit in affected]),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        ):
            if future_tranche.status == "ON_HOLD_DISPUTE":
                continue
            captured, reserved = await capacity(ctx.session, future_tranche.id)
            if captured > reserved:
                await reserve(
                    ctx.session,
                    tranche_id=future_tranche.id,
                    kind="REFUND",
                    amount_paise=captured - reserved,
                    occurrence=f"rolling-cancel:{future_tranche.id}",
                    actor_id=None,
                    now=now,
                )
            for action in (
                "NEXT_DAY_FUNDING_REMINDER_18",
                "NEXT_DAY_FUNDING_REMINDER_1930",
                "NEXT_DAY_FUNDING_EXPIRE",
            ):
                await cancel_action(ctx.session, action, future_tranche.id, now)
            if future_tranche.id != tranche.id:
                await cancel_action(ctx.session, "UNFUNDED_JOB_CANCEL", future_tranche.id, now)
        await _release_reservations(ctx.session, assignment, now)
        if job.status in {"BOOKED", "IN_PROGRESS"}:
            edge = edge_for(Transition.CANCEL, job.status)
            if JobActorKind.SYSTEM not in edge.actors:
                return ctx.noop("system_cancellation_not_authorized")
            previous = job.status
            job.status = edge.to_status
            job.version += 1
            job.updated_at = now
            job.cancelled_at = now
            job.cancelled_by = "system"
            job.cancel_reason = "rolling_funding_unresolved"
            ctx.session.raw.add(
                JobStatusEvent(
                    job_id=job.id,
                    from_status=previous,
                    to_status=edge.to_status,
                    actor_type="system",
                    occurrence_key=occurrence_key(Transition.CANCEL, job.id, str(assignment.id)),
                    reason="funding.rolling_unresolved",
                    created_at=now,
                )
            )
            assignment.status = "cancelled"
            assignment.ended_at = now
            assignment.updated_at = now
        await audit(
            ctx.session,
            "payment.rolling_cancelled",
            assignment.id,
            after={"from_date": day.work_date.isoformat()},
        )
        return ctx.done(cancelled=True)
    return ctx.noop("unsupported")
