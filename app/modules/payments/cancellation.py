"""E9 cancellation settlement from captured principal; no new money or inferred pay."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import func, select

from app.core.errors import Conflict, NotFound
from app.core.uow import TransactionSession
from app.db.models.jobs import BookingAssignment, Job, JobStatusEvent
from app.db.models.payments import EscrowTranche, ExternalPaymentRecord, PaymentOperation
from app.db.models.work import (
    ArrivalCheck,
    HourlyAttendanceFinding,
    HourlySession,
    HourlySessionEvent,
    WorkDay,
    WorkDayEvent,
)
from app.modules.jobs.state import JobActorKind, Transition, edge_for, occurrence_key
from app.modules.payments.funding import audit, cancel_action, notify
from app.modules.payments.handlers import _release_reservations
from app.modules.payments.policy import hourly_amount, split
from app.modules.payments.settlement import capacity, reserve
from app.modules.work.bootstrap import units
from app.modules.work.hourly import approved_base_minutes, payable_seconds, round_minutes
from app.modules.work.hourly_lifecycle import cancellation_evidence


async def _honour(
    session: TransactionSession,
    assignment: BookingAssignment,
    *,
    worker_cancel: bool,
    now: dt.datetime,
    start: dt.datetime,
    settings: Any,
) -> None:
    from app.modules.honour.service import apply_event
    from app.modules.reference.settings_registry import BY_KEY

    class Defaults:
        async def get(self, key: str) -> Any:
            return BY_KEY[key].default

    if worker_cancel:
        await apply_event(
            session,
            user_id=assignment.worker_id,
            role="worker",
            event_type="worker_cancel",
            scope_type="assignment",
            scope_id=str(assignment.id),
            reason="worker_cancel",
            actor_type="user",
            actor_id=assignment.worker_id,
            now=now,
            settings=settings or Defaults(),
            evidence={"assignment_id": str(assignment.id), "cancelled_at": now},
        )
    else:
        window = int(assignment.terms_snapshot.get("cancel_free_window_hours", 12))
        # E9 compensation includes equality; the employer Honour penalty does not.
        if now > start - dt.timedelta(hours=window):
            await apply_event(
                session,
                user_id=assignment.employer_id,
                role="employer",
                event_type="employer_late_cancel",
                scope_type="assignment",
                scope_id=str(assignment.id),
                reason="employer_late_cancel",
                actor_type="user",
                actor_id=assignment.employer_id,
                now=now,
                settings=settings or Defaults(),
                evidence={
                    "assignment_id": str(assignment.id),
                    "cancelled_at": now,
                    "shift_start_at": start,
                    "free_window_hours": window,
                },
            )


def _completed(unit: WorkDay | HourlySession) -> bool:
    if isinstance(unit, WorkDay):
        return (
            unit.status in {"APPROVED", "AUTO_APPROVED", "PAID", "WORK_FINISHED"}
            or unit.work_finished_at is not None
        )
    return (
        unit.status in {"CLOCKED_OUT", "APPROVED", "AUTO_APPROVED", "PAID"}
        or unit.clock_out_at is not None
    )


def _earned(unit: WorkDay | HourlySession) -> int:
    if isinstance(unit, WorkDay):
        if _completed(unit):
            # Prompt 15: accepted wage proposals adjust the earned amount.
            return max(0, unit.agreed_wage_paise + unit.wage_adjustment_paise)
        return 0
    if unit.final_amount_paise is not None and unit.status in {"APPROVED", "AUTO_APPROVED", "PAID"}:
        return unit.final_amount_paise
    # Prompt 16 §4: every hourly quantity derives from the same authoritative
    # ROUND_HALF_UP attendance/payable minutes the work machine persists. The
    # old ``// 60`` integer floor is gone: it was unreachable while
    # ``worked_minutes`` was always written, and it would have disagreed with
    # clock-out by one minute at :30 boundaries.
    if unit.worked_minutes is not None:
        payable = unit.payable_minutes if unit.payable_minutes is not None else unit.worked_minutes
        return hourly_amount(
            unit.rate_per_hour_paise,
            approved_base_minutes(payable_minutes=payable, contracted_max_minutes=unit.max_minutes),
        )
    if unit.clock_out_at is not None and unit.clock_in_at is not None:
        payable = round_minutes(
            payable_seconds(unit.scheduled_start_at, unit.clock_in_at, unit.clock_out_at)
        )
        return hourly_amount(
            unit.rate_per_hour_paise,
            approved_base_minutes(payable_minutes=payable, contracted_max_minutes=unit.max_minutes),
        )
    return 0


async def _arrived(
    session: TransactionSession, unit: WorkDay | HourlySession, now: dt.datetime
) -> bool:
    """Only trusted evidence qualifies for E9's post-arrival compensation."""
    if not isinstance(unit, WorkDay):
        # An explicit, authorized attendance finding is the only non-clock-in route.
        # It is bound to this session and assignment, and its arrival must precede now.
        finding = await session.scalar(
            select(HourlyAttendanceFinding.id)
            .where(
                HourlyAttendanceFinding.session_id == unit.id,
                HourlyAttendanceFinding.assignment_id == unit.assignment_id,
                HourlyAttendanceFinding.determination == "QUALIFYING_ARRIVAL",
                HourlyAttendanceFinding.qualifying_arrival_at <= now,
            )
            .limit(1)
        )
        if finding is not None:
            return True
    arrival = unit.worker_arrived_at if isinstance(unit, WorkDay) else unit.clock_in_at
    if arrival is None or arrival > now:
        return False
    if isinstance(unit, WorkDay):
        if (
            unit.arrival_confirmed_by in {"employer", "admin"}
            and unit.arrival_confirmed_at is not None
            and arrival <= unit.arrival_confirmed_at <= now
        ):
            return True
    else:
        # Hourly confirmation has no actor column. The employer's auditable
        # event is distinct from a worker clock-in or platform auto-confirm.
        confirmation = await session.scalar(
            select(HourlySessionEvent.id)
            .where(
                HourlySessionEvent.session_id == unit.id,
                HourlySessionEvent.assignment_id == unit.assignment_id,
                HourlySessionEvent.actor_type.in_(("employer", "admin")),
                HourlySessionEvent.after_status == "CLOCKED_IN",
                HourlySessionEvent.created_at >= arrival,
                HourlySessionEvent.created_at <= now,
            )
            .limit(1)
        )
        if confirmation is not None:
            return True
    # Optional location is useful when present, but its absence never blocks
    # work or ordinary cancellation. It must belong to this unit/assignment.
    location = await session.scalar(
        select(ArrivalCheck.id)
        .where(
            ArrivalCheck.assignment_id == unit.assignment_id,
            ArrivalCheck.work_day_id == unit.id
            if isinstance(unit, WorkDay)
            else ArrivalCheck.session_id == unit.id,
            ArrivalCheck.within_radius.is_(True),
            ArrivalCheck.captured_at >= unit.scheduled_start_at - dt.timedelta(hours=1),
            ArrivalCheck.captured_at <= now,
        )
        .limit(1)
    )
    return location is not None


def _hourly_base_value(unit: HourlySession) -> int:
    """The immutable original contracted base session value (§2 reference).

    ``computed_amount_paise`` is written once at bootstrap from the accepted
    rate and contracted minutes; it never moves with attendance. Optional
    bonuses and additional-hour top-ups are deliberately excluded.
    """
    # ``computed_amount_paise`` is NOT NULL on every hourly session: bootstrap
    # writes it from the accepted rate and contracted minutes.
    return max(0, int(unit.computed_amount_paise))


def _guarantee_percent(
    assignment: BookingAssignment,
    *,
    now: dt.datetime,
    start: dt.datetime,
    arrived: bool,
    free_hours: int,
) -> int:
    """Frozen cancellation percentages: trusted arrival 50%, late 25%, else 0."""
    if arrived:
        return int(assignment.terms_snapshot.get("cancel_after_arrival_pct", 50))
    if now >= start - dt.timedelta(hours=free_hours):
        return int(assignment.terms_snapshot.get("cancel_late_comp_pct", 25))
    return 0


async def _event_exists(session: TransactionSession, event_key: str) -> bool:
    return (
        await session.scalar(
            select(HourlySessionEvent.id).where(HourlySessionEvent.event_key == event_key)
        )
    ) is not None


async def _already_released(session: TransactionSession, tranche_id: uuid.UUID) -> int:
    """Paise already released from this tranche by an earlier settlement."""
    total = await session.scalar(
        select(func.coalesce(func.sum(PaymentOperation.requested_amount_paise), 0)).where(
            PaymentOperation.tranche_id == tranche_id,
            PaymentOperation.kind == "RELEASE",
        )
    )
    return int(total or 0)


async def _refund_all_conflicts(
    session: TransactionSession,
    *,
    assignment: BookingAssignment,
    work: list[Any],
    prior: str,
    now: dt.datetime,
    start: dt.datetime,
    arrived: Any,
    tranches: list[EscrowTranche],
) -> list[dict[str, Any]]:
    """Policy-protected worker entitlement a ``refund_all`` would destroy.

    E-3: an administrator's refund-all instruction may refund only
    principal beyond the protected entitlement — established earned wages
    **and** applicable cancellation guarantees. Where the policy-mode
    entitlement exceeds the earned-only entitlement for any unit, the
    instruction conflicts and must be refused with this breakdown; it is
    never silently downgraded. Mirrors the settlement loop's branch rules
    read-only (same skip rules, same protected = max(earned, guarantee)).
    """
    free_hours = int(assignment.terms_snapshot.get("cancel_free_window_hours", 12))
    rows: list[dict[str, Any]] = []

    def _policy_pct(unit: Any) -> int:
        return _guarantee_percent(
            assignment,
            now=now,
            start=start,
            arrived=arrived is not None and unit.id == arrived.id,
            free_hours=free_hours,
        )

    if assignment.payment_mode == "RECORD_ONLY":
        records = list(
            (
                await session.execute(
                    select(ExternalPaymentRecord).where(
                        ExternalPaymentRecord.assignment_id == assignment.id
                    )
                )
            )
            .scalars()
            .all()
        )
        for unit in work:
            if not isinstance(unit, HourlySession) or unit.status == "CANCELLED":
                continue
            earned = _earned(unit)
            pct = _policy_pct(unit)
            base_value = _hourly_base_value(unit)
            guarantee = min(split(base_value, pct)[0], base_value) if pct else 0
            protected = max(earned, guarantee)
            primary = next(
                (r for r in records if r.session_id == unit.id and r.kind == "primary"), None
            )
            already_agreed = int(primary.agreed_due_paise) if primary is not None else 0
            if protected > max(earned, already_agreed):
                rows.append(
                    {
                        "unit_id": str(unit.id),
                        "tranche_id": None,
                        "earned_paise": earned,
                        "guarantee_paise": guarantee,
                        "protected_paise": protected,
                        "already_released_paise": 0,
                        "available_paise": None,
                        "existing_agreed_paise": already_agreed,
                    }
                )
        return rows

    for tranche in tranches:
        if tranche.kind == "compensation":
            continue
        unit = next(
            (
                row
                for row in work
                if row.id
                == (tranche.work_day_id if isinstance(row, WorkDay) else tranche.session_id)
            ),
            None,
        )
        if unit is None or unit.status in {"PAID", "CANCELLED", "DISPUTED"}:
            continue
        if tranche.status == "ON_HOLD_DISPUTE":
            continue
        # In-progress hourly hold: policy records max(earned, guarantee).
        if (
            isinstance(unit, HourlySession)
            and tranche.kind in {"hourly", "topup"}
            and unit.clock_in_at is not None
            and unit.clock_out_at is None
            and unit.status not in {"APPROVED", "AUTO_APPROVED", "DISPUTED"}
        ):
            pct = _policy_pct(unit)
            base_value = _hourly_base_value(unit)
            guarantee = min(split(base_value, pct)[0], base_value) if pct else 0
            earned = _earned(unit)
            if guarantee > earned:
                rows.append(
                    {
                        "unit_id": str(unit.id),
                        "tranche_id": str(tranche.id),
                        "earned_paise": earned,
                        "guarantee_paise": guarantee,
                        "protected_paise": max(earned, guarantee),
                        "already_released_paise": 0,
                        "available_paise": None,
                    }
                )
            continue
        if tranche.kind == "topup" and _completed(unit):
            continue
        captured, reserved = await capacity(session, tranche.id)
        available = captured - reserved
        if available <= 0:
            continue
        earned = _earned(unit) if tranche.kind in {"day", "hourly"} else 0
        guarantee = 0
        if (
            isinstance(unit, HourlySession)
            and tranche.kind == "hourly"
            and prior != "accepted_awaiting_funding"
        ):
            pct = _policy_pct(unit)
            if pct > 0:
                base_value = _hourly_base_value(unit)
                guarantee = min(split(base_value, pct)[0], base_value)
        already = await _already_released(session, tranche.id)
        if earned or guarantee:
            worker_policy = min(max(0, max(earned, guarantee) - already), available)
            worker_earned = min(max(0, earned - already), available)
            protected_gross = max(earned, guarantee)
        elif (
            tranche.kind in {"day", "hourly"}
            and prior != "accepted_awaiting_funding"
            and (unit.id == work[0].id or (arrived is not None and unit.id == arrived.id))
        ):
            pct = (
                int(assignment.terms_snapshot.get("cancel_after_arrival_pct", 50))
                if arrived is not None and unit.id == arrived.id
                else (
                    int(assignment.terms_snapshot.get("cancel_late_comp_pct", 25))
                    if unit.id == work[0].id and now >= start - dt.timedelta(hours=free_hours)
                    else 0
                )
            )
            guarantee = split(int(tranche.amount_paise), pct)[0] if pct else 0
            worker_policy = min(guarantee, available)
            worker_earned = 0
            protected_gross = guarantee
        else:
            continue
        if worker_policy > worker_earned:
            rows.append(
                {
                    "unit_id": str(unit.id),
                    "tranche_id": str(tranche.id),
                    "earned_paise": earned,
                    "guarantee_paise": guarantee,
                    "protected_paise": protected_gross,
                    "already_released_paise": already,
                    "available_paise": available,
                    "worker_entitlement_paise": worker_policy,
                    "max_refundable_paise": available - worker_policy,
                }
            )
    return rows


def refund_all_conflict_error(breakdown: list[dict[str, Any]]) -> Conflict:
    """Structured refusal for a refund-all that hits protected entitlement."""
    return Conflict(
        details={
            "reason": "refund_all_conflicts_with_protected_entitlement",
            "settlement_breakdown": breakdown,
        }
    )


async def cancel_with_settlement(
    session: TransactionSession,
    *,
    job_id: uuid.UUID,
    actor: uuid.UUID,
    worker_cancel: bool,
    reason: str,
    now: dt.datetime,
    settings: Any = None,
    admin_force_close: bool = False,
    settlement_mode: str = "policy",
) -> dict[str, Any]:
    """Cancel a booked assignment and settle its captured principal.

    Prompt 18 (D-18-B/G): with ``admin_force_close`` the actor is an
    administrator, never a party — the party-identity check, the Honour
    consequence and the ``CANCEL`` state-machine edge are all bypassed in
    favour of the dedicated ``ADMIN_FORCE_CLOSE`` edge and audit identity.
    ``settlement_mode='refund_all'`` (E-3) is refused with a structured
    breakdown whenever the policy-mode protected entitlement (earned wages
    or the applicable cancellation guarantee, whichever is greater) exceeds
    the earned-only entitlement — it never silently downgrades a protected
    amount. With no such conflict it refunds everything beyond earned.
    An open financial dispute refuses an admin force-close outright: the
    freeze owns adjudication and a settlement must not race it.
    """
    if settlement_mode not in {"policy", "refund_all"}:
        raise Conflict(details={"reason": "invalid_settlement_mode"})
    job = await session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(
            BookingAssignment.job_id == job_id,
            BookingAssignment.status.in_(("accepted_awaiting_funding", "booked", "in_progress")),
        )
        .with_for_update()
    )
    if assignment is None or assignment.payment_mode not in {"ESCROW", "RECORD_ONLY"}:
        raise Conflict(details={"reason": "escrow_assignment_required"})
    if not admin_force_close and actor not in (
        {assignment.worker_id} if worker_cancel else {assignment.employer_id}
    ):
        raise NotFound()
    prior = assignment.status
    work = await units(session, assignment.id)
    if not work:
        raise Conflict(details={"reason": "work_rows_missing"})
    if admin_force_close and any(row.status == "DISPUTED" for row in work):
        raise Conflict(details={"reason": "financial_dispute_freeze"})
    unit_actor = "admin" if admin_force_close else ("worker" if worker_cancel else "employer")
    evidence_reason = "admin_force_close" if admin_force_close else "employer_cancel"
    for row in work:
        model = WorkDay if isinstance(row, WorkDay) else HourlySession
        await session.scalar(select(model).where(model.id == row.id).with_for_update())
    start = work[0].scheduled_start_at
    free_hours = int(assignment.terms_snapshot.get("cancel_free_window_hours", 12))

    def _guarantee_pct(*, arrived_flag: bool) -> int:
        # refund_all (E-3): conflicts with protected entitlement are refused
        # up front (see _refund_all_conflicts); absent a conflict it pays
        # earned only and carves no guarantee/compensation percentage.
        if settlement_mode == "refund_all":
            return 0
        return _guarantee_percent(
            assignment, now=now, start=start, arrived=arrived_flag, free_hours=free_hours
        )

    arrived = None
    for row in reversed(work):
        # PAID units count for trusted arrival: a settled session on a
        # multi-session assignment can still be owed the guarantee excess
        # (see the RECORD_ONLY supplement below). DISPUTED units stay
        # excluded because a dispute freeze owns their adjudication.
        if row.status not in {"CANCELLED", "DISPUTED"} and await _arrived(session, row, now):
            arrived = row
            break
    tranches = (
        (
            await session.execute(
                select(EscrowTranche)
                .where(EscrowTranche.assignment_id == assignment.id)
                .order_by(EscrowTranche.created_at, EscrowTranche.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if admin_force_close and settlement_mode == "refund_all":
        conflicts = await _refund_all_conflicts(
            session,
            assignment=assignment,
            work=work,
            prior=prior,
            now=now,
            start=start,
            arrived=arrived,
            tranches=tranches,
        )
        if conflicts:
            raise refund_all_conflict_error(conflicts)
    operations: list[uuid.UUID] = []
    held: list[str] = []
    for tranche in tranches:
        if tranche.kind == "compensation":
            continue
        unit = next(
            (
                row
                for row in work
                if row.id
                == (tranche.work_day_id if isinstance(row, WorkDay) else tranche.session_id)
            ),
            None,
        )
        if unit is None:
            continue
        if unit.status in {"PAID", "CANCELLED"}:
            continue
        if (
            isinstance(unit, HourlySession)
            and tranche.kind in {"hourly", "topup"}
            and unit.clock_in_at is not None
            and unit.clock_out_at is None
            and unit.status not in {"APPROVED", "AUTO_APPROVED", "DISPUTED"}
        ):
            # Prompt 16 D-16-J: work is in progress. Its principal (and any
            # authorized overage) stays reserved for the earned obligation
            # instead of being refunded or replaced by a compensation
            # percentage of the funding cap, because the worker's actual worked
            # minutes are only fixed at clock-out. The session stays resolvable
            # after cancellation: clock-out + approval pay the earned minutes
            # from this principal and refund the remainder. No end time and no
            # wage is invented here.
            # D-16-O: the guarantee for unresolved attendance is *recorded*, not
            # paid. An immediate percentage refund could destroy a larger earned
            # wage, so the principal and this evidence stay for review.
            hold_pct = _guarantee_pct(arrived_flag=arrived is not None and unit.id == arrived.id)
            base_value = _hourly_base_value(unit)
            hold_guarantee = min(split(base_value, hold_pct)[0], base_value) if hold_pct else 0
            hold_earned = _earned(unit)
            hold_protected = max(hold_earned, hold_guarantee)
            hold_key = f"hourly:{unit.id}:employer_cancel_compensation_hold:{tranche.id}"
            if not await _event_exists(session, hold_key):
                session.raw.add(
                    HourlySessionEvent(
                        session_id=unit.id,
                        assignment_id=assignment.id,
                        event_key=hold_key,
                        before_status=unit.status,
                        after_status=unit.status,
                        actor_type=unit_actor,
                        actor_id=actor,
                        reason="employer_cancel_compensation_hold",
                        evidence=cancellation_evidence(
                            session_id=str(unit.id),
                            assignment_id=str(assignment.id),
                            job_id=str(job.id),
                            payment_mode=assignment.payment_mode,
                            reason_code=evidence_reason,
                            policy_source=f"cancel_after_arrival_pct:{hold_pct}",
                            original_minutes=unit.max_minutes,
                            rate_per_hour_paise=unit.rate_per_hour_paise,
                            original_wage_paise=base_value,
                            total_earned_paise=hold_earned,
                            base_release_paise=hold_guarantee,
                            obligation_paise=hold_protected,
                            kind="employer_cancel_compensation_hold",
                            status=unit.status,
                        ),
                        created_at=now,
                    )
                )
            held.append(str(tranche.id))
            continue
        if tranche.kind == "topup" and _completed(unit):
            # Completed work cannot be refunded by a later cancellation; its
            # optional bonus, if any, remains owned by the work approval flow.
            continue
        if unit.status == "DISPUTED" or tranche.status == "ON_HOLD_DISPUTE":
            continue
        captured, reserved = await capacity(session, tranche.id)
        available = captured - reserved
        if available <= 0:
            continue
        earned = _earned(unit) if tranche.kind in {"day", "hourly"} else 0
        guarantee = 0
        guarantee_pct = 0
        if (
            isinstance(unit, HourlySession)
            and tranche.kind == "hourly"
            and not worker_cancel
            and prior != "accepted_awaiting_funding"
        ):
            # D-16-O: the base cancellation guarantee is carved only from this
            # session's own base principal, never from additional-work top-ups.
            guarantee_pct = _guarantee_pct(
                arrived_flag=arrived is not None and unit.id == arrived.id
            )
            if guarantee_pct > 0:
                base_value = _hourly_base_value(unit)
                guarantee = min(split(base_value, guarantee_pct)[0], base_value)
        earned_part = 0
        compensation_part = 0
        if earned or guarantee:
            # Protect the greater of the established earned base wage and the
            # applicable guarantee, never re-paying what is already released.
            already = await _already_released(session, tranche.id)
            protected = max(earned, guarantee)
            worker = min(max(0, protected - already), available)
            earned_part = min(worker, max(0, earned - already))
            compensation_part = worker - earned_part
        elif (
            not worker_cancel
            and settlement_mode != "refund_all"
            and tranche.kind in {"day", "hourly"}
            and prior != "accepted_awaiting_funding"
            and (unit.id == work[0].id or (arrived is not None and unit.id == arrived.id))
        ):
            pct = (
                int(assignment.terms_snapshot.get("cancel_after_arrival_pct", 50))
                if arrived is not None and unit.id == arrived.id
                else (
                    int(assignment.terms_snapshot.get("cancel_late_comp_pct", 25))
                    if unit.id == work[0].id and now >= start - dt.timedelta(hours=free_hours)
                    else 0
                )
            )
            worker = min(split(tranche.amount_paise, pct)[0], available)
            earned_part = worker
        else:
            worker = 0
        if earned_part:
            rows = await reserve(
                session,
                tranche_id=tranche.id,
                kind="RELEASE",
                amount_paise=earned_part,
                occurrence=f"cancel:worker:{assignment.id}:{tranche.id}",
                actor_id=actor,
                now=now,
            )
            operations.extend(row.id for row in rows)
        if compensation_part:
            rows = await reserve(
                session,
                tranche_id=tranche.id,
                kind="RELEASE",
                amount_paise=compensation_part,
                occurrence=f"compensation:cancel:{assignment.id}:{tranche.id}",
                actor_id=actor,
                now=now,
            )
            operations.extend(row.id for row in rows)
            await notify(
                session,
                "payment.cancellation_compensation",
                tranche.id,
                assignment.worker_id,
                now=now,
            )
        refund = available - worker
        if refund:
            rows = await reserve(
                session,
                tranche_id=tranche.id,
                kind="REFUND",
                amount_paise=refund,
                occurrence=f"cancel:refund:{assignment.id}:{tranche.id}",
                actor_id=actor,
                now=now,
            )
            operations.extend(row.id for row in rows)
    # §2: RECORD_ONLY carries the same authorized obligation without any ESCROW
    # operation or any claim that money already moved.
    obligations: list[str] = []
    if assignment.payment_mode == "RECORD_ONLY" and not worker_cancel:
        for unit in work:
            # PAID is terminal for the session itself, but on a multi-session
            # assignment a settled session can still be owed the guarantee
            # excess over its confirmed obligation; that excess is exactly
            # what the supplement below records. (The ESCROW tranche loop
            # above keeps its PAID skip: no captured principal remains there.)
            if not isinstance(unit, HourlySession) or unit.status == "CANCELLED":
                continue
            earned = _earned(unit)
            guarantee_pct = _guarantee_pct(
                arrived_flag=arrived is not None and unit.id == arrived.id
            )
            base_value = _hourly_base_value(unit)
            guarantee = min(split(base_value, guarantee_pct)[0], base_value) if guarantee_pct else 0
            protected = max(earned, guarantee)
            if protected <= 0:
                continue
            record = await session.scalar(
                select(ExternalPaymentRecord)
                .where(
                    ExternalPaymentRecord.session_id == unit.id,
                    ExternalPaymentRecord.kind == "primary",
                )
                .with_for_update()
            )
            supplement: ExternalPaymentRecord | None = None
            if record is None:
                record = ExternalPaymentRecord(
                    assignment_id=assignment.id,
                    payment_mode="RECORD_ONLY",
                    work_day_id=None,
                    session_id=unit.id,
                    agreed_due_paise=protected,
                    confirmed_total_paise=0,
                    balance_paise=protected,
                    state="OUTSTANDING",
                    version=1,
                    kind="primary",
                    occurrence_key=None,
                )
                session.raw.add(record)
                await session.flush()
            elif protected > record.agreed_due_paise:
                # The established obligation is a 0005 immutable identity: it
                # can never grow here (the trigger refuses the rewrite and the
                # runtime role has no UPDATE grant on the column). The excess
                # protected entitlement therefore survives as a distinct
                # supplemental obligation keyed by this cancellation
                # occurrence — payable, confirmable and adjudicable through
                # the same record paths — while the primary's confirmed and
                # waived facts are preserved exactly. Total outstanding is
                # primary balance + (protected - primary agreed)
                # = protected - primary confirmed - primary waived.
                supplement_key = f"hourly:{unit.id}:employer_cancel_supplement:{assignment.id}"
                supplement = await session.scalar(
                    select(ExternalPaymentRecord)
                    .where(ExternalPaymentRecord.occurrence_key == supplement_key)
                    .with_for_update()
                )
                if supplement is None:
                    supplement = ExternalPaymentRecord(
                        assignment_id=assignment.id,
                        payment_mode="RECORD_ONLY",
                        work_day_id=None,
                        session_id=unit.id,
                        agreed_due_paise=protected - record.agreed_due_paise,
                        confirmed_total_paise=0,
                        balance_paise=protected - record.agreed_due_paise,
                        state="OUTSTANDING",
                        version=1,
                        kind="cancellation_supplement",
                        occurrence_key=supplement_key,
                    )
                    session.raw.add(supplement)
                    await session.flush()
            # Mirror the unit payment state from ALL of the unit's records:
            # an outstanding supplement means the unit is no longer settled
            # even when the primary record was fully confirmed beforehand.
            unit_records = list(
                (
                    await session.execute(
                        select(ExternalPaymentRecord).where(
                            ExternalPaymentRecord.session_id == unit.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            total_balance = sum(int(r.balance_paise) for r in unit_records)
            total_confirmed = sum(int(r.confirmed_total_paise) for r in unit_records)
            if supplement is not None and total_balance > 0:
                unit.payment_settled_at = None
            if total_balance > 0:
                unit.payment_state = "PARTIALLY_PAID" if total_confirmed > 0 else "DUE"
            elif record.state in {"OUTSTANDING", "PARTIALLY_PAID"}:
                unit.payment_state = "DUE" if record.state == "OUTSTANDING" else "PARTIALLY_PAID"
            obligation_key = f"hourly:{unit.id}:employer_cancel_compensation"
            if await _event_exists(session, obligation_key):
                obligations.append(str(record.id))
                if supplement is not None:
                    obligations.append(str(supplement.id))
                continue
            session.raw.add(
                HourlySessionEvent(
                    session_id=unit.id,
                    assignment_id=assignment.id,
                    event_key=obligation_key,
                    before_status=unit.status,
                    after_status=unit.status,
                    actor_type=unit_actor,
                    actor_id=actor,
                    reason="employer_cancel_compensation",
                    evidence=cancellation_evidence(
                        session_id=str(unit.id),
                        assignment_id=str(assignment.id),
                        job_id=str(job.id),
                        payment_mode="RECORD_ONLY",
                        reason_code=evidence_reason,
                        policy_source=f"cancel_after_arrival_pct:{guarantee_pct}",
                        original_minutes=unit.max_minutes,
                        rate_per_hour_paise=unit.rate_per_hour_paise,
                        original_wage_paise=base_value,
                        total_earned_paise=earned,
                        base_release_paise=guarantee,
                        obligation_paise=protected,
                        kind="employer_cancel_compensation",
                        status=record.state,
                    ),
                    created_at=now,
                )
            )
            obligations.append(str(record.id))
            for user_id in (assignment.worker_id, assignment.employer_id):
                await notify(session, "external_payment.due", record.id, user_id, now=now)
            if supplement is not None:
                obligations.append(str(supplement.id))
                for user_id in (assignment.worker_id, assignment.employer_id):
                    await notify(session, "external_payment.due", supplement.id, user_id, now=now)

    for unit in work:
        if (
            unit.status not in {"SCHEDULED", "UNFUNDED", "ON_THE_WAY"}
            or unit.scheduled_end_at <= now
        ):
            continue
        old = unit.status
        unit.status = "CANCELLED"
        unit.updated_at = now
        if isinstance(unit, WorkDay):
            session.raw.add(
                WorkDayEvent(
                    work_day_id=unit.id,
                    assignment_id=assignment.id,
                    event_key=f"cancel:{assignment.id}:{unit.id}",
                    before_status=old,
                    after_status="CANCELLED",
                    actor_type=unit_actor,
                    actor_id=actor,
                    reason=reason,
                    created_at=now,
                )
            )
        else:
            session.raw.add(
                HourlySessionEvent(
                    session_id=unit.id,
                    assignment_id=assignment.id,
                    event_key=f"cancel:{assignment.id}:{unit.id}",
                    before_status=old,
                    after_status="CANCELLED",
                    actor_type=unit_actor,
                    actor_id=actor,
                    reason=reason,
                    created_at=now,
                )
            )
    assignment.status = "cancelled"
    assignment.ended_at = now
    assignment.updated_at = now
    previous = job.status
    if admin_force_close:
        edge = edge_for(Transition.ADMIN_FORCE_CLOSE, previous)
        actor_kind = JobActorKind.ADMIN
    else:
        edge = edge_for(Transition.CANCEL, previous)
        actor_kind = JobActorKind.WORKER if worker_cancel else JobActorKind.EMPLOYER
    if actor_kind not in edge.actors:
        raise Conflict(details={"reason": "cancellation_actor_not_authorized"})
    job.status = edge.to_status
    job.cancelled_by = unit_actor
    job.cancel_reason = reason
    job.cancelled_at = now
    job.version += 1
    job.updated_at = now
    session.raw.add(
        JobStatusEvent(
            job_id=job.id,
            from_status=previous,
            to_status=edge.to_status,
            actor_type=unit_actor,
            actor_id=actor,
            reason=f"{'admin_force_close' if admin_force_close else 'job.cancelled'}:{reason}",
            occurrence_key=occurrence_key(edge.transition, job.id, str(assignment.id)),
            created_at=now,
        )
    )
    await _release_reservations(session, assignment, now)
    await cancel_action(session, "FUNDING_WINDOW_EXPIRE", assignment.id, now)
    await cancel_action(session, "FUNDING_REMINDER", assignment.id, now)
    for tranche in tranches:
        for action in (
            "NEXT_DAY_FUNDING_REMINDER_18",
            "NEXT_DAY_FUNDING_REMINDER_1930",
            "NEXT_DAY_FUNDING_EXPIRE",
            "UNFUNDED_JOB_CANCEL",
        ):
            await cancel_action(session, action, tranche.id, now)
    if prior != "accepted_awaiting_funding" and not admin_force_close:
        # An admin force-close attributes no fault to either party (D-18-G).
        await _honour(
            session,
            assignment,
            worker_cancel=worker_cancel,
            now=now,
            start=start,
            settings=settings,
        )
    await audit(
        session,
        "payment.admin_force_close_settlement"
        if admin_force_close
        else "payment.cancellation_settlement",
        assignment.id,
        actor_id=actor,
        after={
            "operations": [str(row) for row in operations],
            "held_for_work_in_progress": held,
            "record_only_obligations": obligations,
            "actor": unit_actor,
            "settlement_mode": settlement_mode,
        },
    )
    return {
        "job": job,
        "assignment_id": assignment.id,
        "operations": [str(row) for row in operations],
        "held_for_work_in_progress": held,
        "record_only_obligations": obligations,
    }


async def force_close_exposure(
    session: TransactionSession,
    *,
    job_id: uuid.UUID,
    settlement_mode: str,
    now: dt.datetime,
) -> tuple[int, uuid.UUID | None]:
    """Worker-bound paise a force-close would commit, without mutating.

    Mirrors the tranche loop in :func:`cancel_with_settlement` exactly (same
    skip rules, same protected = max(earned, guarantee) arithmetic, same
    already-released netting) so the maker-checker gate in Prompt 18 prices
    the operation it would actually execute. RECORD_ONLY exposure is the
    outstanding record balance plus any hourly guarantee excess the
    settlement would newly record. Returns ``(0, None)`` when no live
    assignment exists.
    """
    assignment = await session.scalar(
        select(BookingAssignment).where(
            BookingAssignment.job_id == job_id,
            BookingAssignment.status.in_(("accepted_awaiting_funding", "booked", "in_progress")),
        )
    )
    if assignment is None:
        return 0, None
    prior = assignment.status
    work = await units(session, assignment.id)
    if not work:
        return 0, assignment.id
    start = work[0].scheduled_start_at
    free_hours = int(assignment.terms_snapshot.get("cancel_free_window_hours", 12))

    def _pct(arrived_flag: bool) -> int:
        if settlement_mode == "refund_all":
            return 0
        return _guarantee_percent(
            assignment, now=now, start=start, arrived=arrived_flag, free_hours=free_hours
        )

    arrived = None
    for row in reversed(work):
        if row.status not in {"CANCELLED", "DISPUTED"} and await _arrived(session, row, now):
            arrived = row
            break
    if settlement_mode == "refund_all":
        # E-3: exposure never prices a refund-all that would destroy
        # policy-protected entitlement; the instruction is refused with
        # the same structured breakdown settlement would raise.
        check_tranches: list[EscrowTranche] = []
        if assignment.payment_mode != "RECORD_ONLY":
            check_tranches = list(
                (
                    await session.execute(
                        select(EscrowTranche).where(EscrowTranche.assignment_id == assignment.id)
                    )
                )
                .scalars()
                .all()
            )
        conflicts = await _refund_all_conflicts(
            session,
            assignment=assignment,
            work=work,
            prior=prior,
            now=now,
            start=start,
            arrived=arrived,
            tranches=check_tranches,
        )
        if conflicts:
            raise refund_all_conflict_error(conflicts)
    if assignment.payment_mode == "RECORD_ONLY":
        exposure = 0
        records = list(
            (
                await session.execute(
                    select(ExternalPaymentRecord).where(
                        ExternalPaymentRecord.assignment_id == assignment.id
                    )
                )
            )
            .scalars()
            .all()
        )
        exposure += sum(int(r.balance_paise) for r in records)
        for unit in work:
            if not isinstance(unit, HourlySession) or unit.status == "CANCELLED":
                continue
            pct = _pct(arrived is not None and unit.id == arrived.id)
            base_value = _hourly_base_value(unit)
            guarantee = min(split(base_value, pct)[0], base_value) if pct else 0
            protected = max(_earned(unit), guarantee)
            primary = next(
                (r for r in records if r.session_id == unit.id and r.kind == "primary"), None
            )
            if primary is not None and protected > primary.agreed_due_paise:
                exposure += protected - primary.agreed_due_paise
            elif primary is None:
                exposure += protected
        return exposure, assignment.id
    tranches = (
        (
            await session.execute(
                select(EscrowTranche).where(EscrowTranche.assignment_id == assignment.id)
            )
        )
        .scalars()
        .all()
    )
    exposure = 0
    for tranche in tranches:
        if tranche.kind == "compensation":
            continue
        t_unit = next(
            (
                row
                for row in work
                if row.id
                == (tranche.work_day_id if isinstance(row, WorkDay) else tranche.session_id)
            ),
            None,
        )
        if t_unit is None or t_unit.status in {"PAID", "CANCELLED", "DISPUTED"}:
            continue
        if tranche.status == "ON_HOLD_DISPUTE":
            continue
        if (
            isinstance(t_unit, HourlySession)
            and tranche.kind in {"hourly", "topup"}
            and t_unit.clock_in_at is not None
            and t_unit.clock_out_at is None
            and t_unit.status not in {"APPROVED", "AUTO_APPROVED", "DISPUTED"}
        ):
            pct = _pct(arrived is not None and t_unit.id == arrived.id)
            base_value = _hourly_base_value(t_unit)
            guarantee = min(split(base_value, pct)[0], base_value) if pct else 0
            exposure += max(_earned(t_unit), guarantee)
            continue
        if tranche.kind == "topup" and _completed(t_unit):
            continue
        captured, reserved = await capacity(session, tranche.id)
        available = captured - reserved
        if available <= 0:
            continue
        earned = _earned(t_unit) if tranche.kind in {"day", "hourly"} else 0
        guarantee = 0
        if (
            isinstance(t_unit, HourlySession)
            and tranche.kind == "hourly"
            and prior != "accepted_awaiting_funding"
        ):
            pct = _pct(arrived is not None and t_unit.id == arrived.id)
            if pct > 0:
                base_value = _hourly_base_value(t_unit)
                guarantee = min(split(base_value, pct)[0], base_value)
        if earned or guarantee:
            already = await _already_released(session, tranche.id)
            exposure += min(max(0, max(earned, guarantee) - already), available)
        elif (
            settlement_mode != "refund_all"
            and tranche.kind in {"day", "hourly"}
            and prior != "accepted_awaiting_funding"
            and (t_unit.id == work[0].id or (arrived is not None and t_unit.id == arrived.id))
        ):
            pct = (
                int(assignment.terms_snapshot.get("cancel_after_arrival_pct", 50))
                if arrived is not None and t_unit.id == arrived.id
                else (
                    int(assignment.terms_snapshot.get("cancel_late_comp_pct", 25))
                    if t_unit.id == work[0].id and now >= start - dt.timedelta(hours=free_hours)
                    else 0
                )
            )
            exposure += min(split(tranche.amount_paise, pct)[0], available)
    return exposure, assignment.id
