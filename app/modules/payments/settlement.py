"""Operation-level settlement, separate P2/P3 evidence and conserved capacity."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict, NotFound
from app.core.uow import TransactionSession
from app.db.models.disputes import Dispute
from app.db.models.payments import (
    EscrowTranche,
    LedgerGroup,
    PaymentCapture,
    PaymentEvent,
    PaymentOperation,
    ProviderCall,
)
from app.db.models.trust_ops import OutboxEvent
from app.db.models.work import HourlySession, WorkDay
from app.modules.payments.funding import audit, lock_tranche, notify
from app.modules.payments.ledger import ConfirmedEvidence, PostingKind, post_confirmed_group
from app.modules.payments.operations import _stable_operation_key
from app.modules.scheduler import service as scheduler


async def capacity(
    session: TransactionSession, tranche_id: uuid.UUID, capture_id: uuid.UUID | None = None
) -> tuple[int, int]:
    captures = select(func.coalesce(func.sum(PaymentCapture.actual_paise), 0)).where(
        PaymentCapture.tranche_id == tranche_id, PaymentCapture.disposition == "APPLIED"
    )
    if capture_id is not None:
        captures = captures.where(PaymentCapture.id == capture_id)
    captured = int(await session.scalar(captures) or 0)
    operations = (
        (
            await session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == tranche_id,
                    PaymentOperation.capture_id == capture_id
                    if capture_id is not None
                    else PaymentOperation.id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    reserved = 0
    for operation in operations:
        if operation.status == "CONFIRMED":
            reserved += int(operation.confirmed_amount_paise or 0)
        elif operation.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"}:
            reserved += operation.requested_amount_paise
    return captured, reserved


async def derive_status(session: TransactionSession, tranche: EscrowTranche) -> None:
    from app.modules.payments.tranches import transition

    if tranche.status == "ON_HOLD_DISPUTE":
        return
    captured, _ = await capacity(session, tranche.id)
    if (
        tranche.released_to_worker_paise + tranche.refunded_to_employer_paise == captured
        and captured > 0
    ):
        if tranche.released_to_worker_paise and tranche.refunded_to_employer_paise:
            await transition(session, tranche, "PARTIALLY_RELEASED")
        elif tranche.released_to_worker_paise:
            await transition(session, tranche, "RELEASED")
        else:
            await transition(session, tranche, "REFUNDED")
        return
    rows = (
        (
            await session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id == tranche.id,
                    PaymentOperation.status.in_(("REQUESTED", "SUBMITTED", "UNKNOWN")),
                )
            )
        )
        .scalars()
        .all()
    )
    if any(row.kind == "RELEASE" for row in rows):
        await transition(session, tranche, "RELEASING")
    elif any(row.kind == "REFUND" for row in rows):
        await transition(session, tranche, "REFUNDING")
    elif tranche.released_to_worker_paise:
        await transition(session, tranche, "PARTIALLY_RELEASED")
    elif tranche.funded_at is not None:
        await transition(session, tranche, "FUNDED")


async def sync_work_payment(
    session: TransactionSession,
    tranche: EscrowTranche,
    *,
    now: dt.datetime,
    settings: Any = None,
) -> None:
    """Mirror confirmed financial facts, never approval or provider acknowledgement.

    Prompt 15: the transition into SETTLED is the only moment a daily unit
    may become PAID, so the work lifecycle hook runs here (provider-confirmed
    evidence only) with the caller's clock/settings threaded through.
    """
    model = WorkDay if tranche.work_day_id is not None else HourlySession
    unit_id = tranche.work_day_id or tranche.session_id
    if unit_id is None:
        return
    unit = await session.scalar(select(model).where(model.id == unit_id).with_for_update())
    if unit is None or unit.payment_state == "WAIVED_BY_VALID_DECISION":
        return
    linked = (
        (
            await session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == tranche.assignment_id,
                    EscrowTranche.work_day_id == tranche.work_day_id
                    if tranche.work_day_id is not None
                    else EscrowTranche.session_id == tranche.session_id,
                )
            )
        )
        .scalars()
        .all()
    )
    if any(row.status == "ON_HOLD_DISPUTE" for row in linked):
        unit.payment_state = "CONTESTED"
        return
    base = next((row for row in linked if row.kind in {"day", "hourly"}), None)
    if base is None:
        return
    captures = (
        (
            await session.execute(
                select(PaymentCapture).where(
                    PaymentCapture.tranche_id.in_([row.id for row in linked]),
                    PaymentCapture.disposition == "APPLIED",
                )
            )
        )
        .scalars()
        .all()
    )
    operations = (
        (
            await session.execute(
                select(PaymentOperation).where(
                    PaymentOperation.tranche_id.in_([row.id for row in linked]),
                    PaymentOperation.capture_id.in_([row.id for row in captures]),
                )
            )
        )
        .scalars()
        .all()
    )
    if not captures:
        return
    base_captures = {row.id for row in captures if row.tranche_id == base.id}
    base_principal = sum(row.actual_paise for row in captures if row.id in base_captures)
    confirmed = [row for row in operations if row.status == "CONFIRMED"]
    pending = [row for row in operations if row.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"}]
    base_confirmed = sum(
        row.confirmed_amount_paise or 0 for row in confirmed if row.capture_id in base_captures
    )
    if base_principal and base_confirmed == base_principal and not pending:
        optional_due = False
        for row in linked:
            if row.id == base.id or row.kind == "compensation":
                continue
            own = [op for op in operations if op.tranche_id == row.id and op.status != "FAILED"]
            if own and row.funded_at is not None:
                principal = sum(cap.actual_paise for cap in captures if cap.tranche_id == row.id)
                settled = sum(
                    op.confirmed_amount_paise or 0 for op in own if op.status == "CONFIRMED"
                )
                optional_due = optional_due or settled < principal
        if not optional_due:
            was_settled = unit.payment_state == "SETTLED"
            unit.payment_state = "SETTLED"
            if not was_settled:
                # Prompt 17: the complaint window anchors here — the first
                # provider-confirmed SETTLED mirror, never updated_at.
                unit.payment_settled_at = now
            if not was_settled and isinstance(unit, WorkDay):
                from app.modules.work.lifecycle import on_unit_payment_settled

                await on_unit_payment_settled(
                    session,
                    unit,
                    now=now,
                    settings=settings,
                )
            elif not was_settled and isinstance(unit, HourlySession):
                # Prompt 16 §5: the hourly PAID callback is the mirror of the
                # daily one and runs only on provider-confirmed settlement.
                from app.modules.work.hourly_lifecycle import on_hourly_settled

                await on_hourly_settled(session, unit, now=now, settings=settings)
            return
    if any(row.kind == "RELEASE" and row.capture_id in base_captures for row in confirmed):
        unit.payment_state = "PARTIALLY_PAID"
    elif operations and any(row.status != "FAILED" for row in operations):
        unit.payment_state = "PENDING"


async def reserve(
    session: TransactionSession,
    *,
    tranche_id: uuid.UUID,
    kind: str,
    amount_paise: int,
    occurrence: str,
    actor_id: uuid.UUID | None,
    now: dt.datetime,
    capture_id: uuid.UUID | None = None,
    unexpected: bool = False,
    dispute_authorized: bool = False,
) -> list[PaymentOperation]:
    if (
        kind not in {"RELEASE", "REFUND"}
        or type(amount_paise) is not int
        or amount_paise <= 0
        or not 1 <= len(occurrence) <= 160
    ):
        raise Conflict(details={"reason": "invalid_settlement_intent"})
    _, assignment, tranche = await lock_tranche(session, tranche_id)
    if assignment.payment_mode != "ESCROW" or assignment.provider != "mock":
        raise Conflict(details={"reason": "escrow_mock_required"})
    if tranche.status == "ON_HOLD_DISPUTE" and not dispute_authorized and not unexpected:
        raise Conflict(details={"reason": "financial_dispute_freeze"})
    if tranche.status == "ON_HOLD_DISPUTE" and dispute_authorized:
        from app.modules.payments.tranches import transition

        await transition(
            session, tranche, "RELEASING" if kind == "RELEASE" else "REFUNDING", actor_id=actor_id
        )
    rows = (
        (
            await session.execute(
                select(PaymentCapture)
                .where(
                    PaymentCapture.tranche_id == tranche.id,
                    PaymentCapture.id == capture_id
                    if capture_id is not None
                    else PaymentCapture.id.is_not(None),
                )
                .order_by(PaymentCapture.created_at, PaymentCapture.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        raise Conflict(details={"reason": "capture_required"})
    existing = (
        (
            await session.execute(
                select(PaymentOperation)
                .where(PaymentOperation.tranche_id == tranche.id, PaymentOperation.kind == kind)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    prior = [
        row
        for row in existing
        if row.operation_key
        in {
            _stable_operation_key(
                assignment_id=assignment.id,
                tranche_id=tranche.id,
                capture_id=capture.id,
                kind=kind,
                occurrence_key=occurrence,
            )
            for capture in rows
        }
    ]
    if prior:
        if sum(row.requested_amount_paise for row in prior) != amount_paise:
            raise Conflict(details={"reason": "financial_operation_identity_conflict"})
        return prior
    if not unexpected and tranche.hold_until is not None and now >= tranche.hold_until:
        # The warning timer owns extension/alerting; never silently submit a
        # movement after the provider's last confirmed hold deadline.
        raise Conflict(details={"reason": "provider_hold_expired"})
    available: list[tuple[PaymentCapture, int]] = []
    for row in rows:
        if unexpected:
            if (
                row.disposition not in {"AMOUNT_MISMATCH", "LATE_REFUND_REQUIRED", "UNMATCHED"}
                or kind != "REFUND"
            ):
                continue
            used = await session.scalar(
                select(func.coalesce(func.sum(PaymentOperation.requested_amount_paise), 0)).where(
                    PaymentOperation.capture_id == row.id,
                    PaymentOperation.kind == "REFUND",
                    PaymentOperation.status != "FAILED",
                )
            )
            available.append((row, row.actual_paise - int(used or 0)))
        else:
            if row.disposition != "APPLIED":
                continue
            captured, reserved = await capacity(session, tranche.id, row.id)
            available.append((row, captured - reserved))
    if sum(value for _, value in available) < amount_paise:
        raise Conflict(details={"reason": "capture_capacity_exceeded"})
    left = amount_paise
    created = []
    for capture, capacity_paise in available:
        if left == 0:
            break
        portion = min(left, capacity_paise)
        if portion <= 0:
            continue
        key = _stable_operation_key(
            assignment_id=assignment.id,
            tranche_id=tranche.id,
            capture_id=capture.id,
            kind=kind,
            occurrence_key=occurrence,
        )
        operation = PaymentOperation(
            tranche_id=tranche.id,
            assignment_id=assignment.id,
            capture_id=capture.id,
            kind=kind,
            requested_amount_paise=portion,
            operation_key=key,
            provider="mock",
            status="REQUESTED",
            attempts=0,
        )
        session.raw.add(operation)
        await session.flush()
        call_key = key
        call = ProviderCall(
            tranche_id=tranche.id,
            operation="release" if kind == "RELEASE" else "refund",
            idempotency_ref=call_key,
            request={
                "operation_key": key,
                "capture_id": str(capture.id),
                "amount_paise": portion,
                "kind": kind,
                "phase": "P3" if kind == "RELEASE" else "P4",
                "occurrence": occurrence,
                "unexpected": unexpected,
            },
            status="pending",
            attempts=0,
        )
        session.raw.add(call)
        await session.execute(
            insert(OutboxEvent)
            .values(
                event_key=f"settlement:{key}",
                event_type="escrow.settlement_requested",
                aggregate_type="payment_operation",
                aggregate_id=operation.id,
                payload={"operation_id": str(operation.id)},
                next_attempt_at=now,
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        )
        await audit(
            session,
            "payment.operation_reserved",
            operation.id,
            actor_id=actor_id,
            after={"kind": kind, "amount_paise": portion, "occurrence": occurrence},
        )
        created.append(operation)
        left -= portion
    if left:
        raise Conflict(details={"reason": "capture_capacity_exceeded"})
    if not unexpected:
        await derive_status(session, tranche)
        await sync_work_payment(session, tranche, now=now)
    await scheduler.schedule(
        session,
        action_type="TRANCHE_STUCK_CHECK",
        entity_type="escrow_tranche",
        entity_id=tranche.id,
        run_at=now + dt.timedelta(minutes=30),
    )
    return created


async def release_tranche(
    session: TransactionSession,
    *,
    tranche_id: uuid.UUID,
    worker_amount: int,
    reason: str,
    actor: uuid.UUID | None,
    now: dt.datetime,
    refund_remainder: bool = True,
) -> list[PaymentOperation]:
    if type(worker_amount) is not int or worker_amount < 0:
        raise Conflict(details={"reason": "invalid_settlement_amount"})
    result = (
        []
        if worker_amount == 0
        else await reserve(
            session,
            tranche_id=tranche_id,
            kind="RELEASE",
            amount_paise=worker_amount,
            occurrence=reason,
            actor_id=actor,
            now=now,
        )
    )
    if refund_remainder:
        _, assignment, _ = await lock_tranche(session, tranche_id)
        captured, reserved = await capacity(session, tranche_id)
        captures = (
            (
                await session.execute(
                    select(PaymentCapture.id).where(
                        PaymentCapture.tranche_id == tranche_id,
                        PaymentCapture.disposition == "APPLIED",
                    )
                )
            )
            .scalars()
            .all()
        )
        keys = {
            _stable_operation_key(
                assignment_id=assignment.id,
                tranche_id=tranche_id,
                capture_id=capture_id,
                kind="REFUND",
                occurrence_key=f"{reason}:remainder",
            )
            for capture_id in captures
        }
        prior_refunds = (
            (
                await session.execute(
                    select(PaymentOperation).where(PaymentOperation.operation_key.in_(keys))
                )
            )
            .scalars()
            .all()
        )
        if prior_refunds:
            result.extend(prior_refunds)
        if captured > reserved and not prior_refunds:
            result.extend(
                await reserve(
                    session,
                    tranche_id=tranche_id,
                    kind="REFUND",
                    amount_paise=captured - reserved,
                    occurrence=f"{reason}:remainder",
                    actor_id=actor,
                    now=now,
                )
            )
    return result


async def refund_tranche(
    session: TransactionSession,
    *,
    tranche_id: uuid.UUID,
    amount_paise: int,
    reason: str,
    actor: uuid.UUID | None,
    now: dt.datetime,
) -> list[PaymentOperation]:
    return await reserve(
        session,
        tranche_id=tranche_id,
        kind="REFUND",
        amount_paise=amount_paise,
        occurrence=reason,
        actor_id=actor,
        now=now,
    )


async def _dispute_matches(
    session: TransactionSession, assignment_id: uuid.UUID, tranche: EscrowTranche, dispute: Dispute
) -> bool:
    if dispute.scope_type == "work_day":
        return dispute.assignment_id == assignment_id and dispute.work_day_id == tranche.work_day_id
    if dispute.scope_type == "hourly_session":
        return dispute.assignment_id == assignment_id and dispute.session_id == tranche.session_id
    if dispute.scope_type == "assignment":
        if dispute.assignment_id != assignment_id:
            return False
    elif dispute.scope_type == "job":
        from app.db.models.jobs import BookingAssignment

        job_id = await session.scalar(
            select(BookingAssignment.job_id).where(BookingAssignment.id == assignment_id)
        )
        if dispute.job_id != job_id:
            return False
    else:
        return False
    from app.modules.work.bootstrap import units

    work = await units(session, assignment_id)
    return len(work) == 1 and (work[0].id == (tranche.work_day_id or tranche.session_id))


async def freeze_tranche(
    session: TransactionSession,
    *,
    tranche_id: uuid.UUID,
    dispute_id: uuid.UUID,
    actor: uuid.UUID | None,
    now: dt.datetime,
) -> None:
    from app.modules.payments.funding import cancel_action
    from app.modules.payments.handlers import request_hold
    from app.modules.payments.tranches import transition

    _, assignment, tranche = await lock_tranche(session, tranche_id)
    dispute = await session.scalar(
        select(Dispute).where(Dispute.id == dispute_id).with_for_update()
    )
    if (
        dispute is None
        or dispute.kind != "FINANCIAL"
        or dispute.status in {"RESOLVED", "CLOSED"}
        or not await _dispute_matches(session, assignment.id, tranche, dispute)
    ):
        raise Conflict(details={"reason": "financial_dispute_scope_invalid"})
    captured, reserved = await capacity(session, tranche.id)
    if captured <= reserved:
        raise Conflict(details={"reason": "financial_operation_committed_or_unfunded"})
    await transition(session, tranche, "ON_HOLD_DISPUTE", actor_id=actor)
    await sync_work_payment(session, tranche, now=now)
    work_id = tranche.work_day_id or tranche.session_id
    if work_id is None:
        raise Conflict(details={"reason": "tranche_work_unit_missing"})
    await cancel_action(session, "AUTO_APPROVE", work_id, now)
    await request_hold(session, tranche, now)


async def settle_dispute(
    session: TransactionSession,
    *,
    tranche_id: uuid.UUID,
    dispute_id: uuid.UUID,
    actor: uuid.UUID,
    now: dt.datetime,
) -> list[PaymentOperation]:
    from app.modules.payments.policy import split

    _, assignment, tranche = await lock_tranche(session, tranche_id)
    dispute = await session.scalar(
        select(Dispute).where(Dispute.id == dispute_id).with_for_update()
    )
    if (
        dispute is None
        or dispute.kind != "FINANCIAL"
        or dispute.status not in {"RESOLVED", "CLOSED"}
        or dispute.decided_by is None
        or dispute.decided_at is None
        or not await _dispute_matches(session, assignment.id, tranche, dispute)
    ):
        raise Conflict(details={"reason": "financial_dispute_decision_required"})
    if dispute.decision == "SPLIT" and dispute.split_worker_pct is not None:
        pct = dispute.split_worker_pct
    elif dispute.decision == "FAVOUR_WORKER":
        pct = 100
    elif dispute.decision == "FAVOUR_EMPLOYER":
        pct = 0
    else:
        raise Conflict(details={"reason": "financial_dispute_no_monetary_decision"})
    captures = (
        (
            await session.execute(
                select(PaymentCapture.id).where(
                    PaymentCapture.tranche_id == tranche.id, PaymentCapture.disposition == "APPLIED"
                )
            )
        )
        .scalars()
        .all()
    )
    keys = {
        _stable_operation_key(
            assignment_id=assignment.id,
            tranche_id=tranche.id,
            capture_id=capture_id,
            kind=kind,
            occurrence_key=f"dispute:{dispute.id}:{kind.lower()}",
        )
        for capture_id in captures
        for kind in ("RELEASE", "REFUND")
    }
    prior = (
        (
            await session.execute(
                select(PaymentOperation)
                .where(PaymentOperation.operation_key.in_(keys))
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if prior:
        return list(prior)
    captured, reserved = await capacity(session, tranche.id)
    if captured - reserved < 0:
        raise Conflict(details={"reason": "capture_capacity_exceeded"})
    worker, employer = split(captured - reserved, pct)
    result = []
    for kind, amount in (("RELEASE", worker), ("REFUND", employer)):
        if not amount:
            continue
        result.extend(
            await reserve(
                session,
                tranche_id=tranche.id,
                kind=kind,
                amount_paise=amount,
                occurrence=f"dispute:{dispute.id}:{kind.lower()}",
                actor_id=actor,
                now=now,
                dispute_authorized=True,
            )
        )
    if result:
        dispute.settlement_status = "PENDING"
    return result


async def _sync_dispute_settlement(
    session: TransactionSession, call: ProviderCall | None, operation: PaymentOperation
) -> None:
    occurrence = (call.request if call else {}).get("occurrence", "")
    if not isinstance(occurrence, str) or not occurrence.startswith("dispute:"):
        return
    parts = occurrence.split(":")
    if len(parts) != 3:
        return
    try:
        dispute_id = uuid.UUID(parts[1])
    except ValueError:
        return
    dispute = await session.scalar(
        select(Dispute).where(Dispute.id == dispute_id).with_for_update()
    )
    if dispute is None or dispute.settlement_status in {"NOT_APPLICABLE", "SETTLED"}:
        return
    # Prompt 17 multi-tranche adjudication: gather this dispute's operations
    # across *every* adjudicated tranche via their durable occurrence
    # identity (``dispute:{id}:release|refund`` on the provider call), never
    # from the single tranche that happened to confirm first — otherwise a
    # two-tranche split would report SETTLED while the other tranche is
    # still in flight.
    occurrences = (f"dispute:{dispute.id}:release", f"dispute:{dispute.id}:refund")
    refs = (
        (
            await session.execute(
                select(ProviderCall.idempotency_ref).where(
                    ProviderCall.request["occurrence"].astext.in_(occurrences)
                )
            )
        )
        .scalars()
        .all()
    )
    if not refs:
        return
    rows = (
        (
            await session.execute(
                select(PaymentOperation).where(PaymentOperation.operation_key.in_(refs))
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return
    if all(row.status == "CONFIRMED" for row in rows):
        dispute.settlement_status = "SETTLED"
    elif any(row.status == "CONFIRMED" for row in rows):
        dispute.settlement_status = "PARTIALLY_SETTLED"
    elif any(row.status == "FAILED" for row in rows) and not any(
        row.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"} for row in rows
    ):
        dispute.settlement_status = "OUTSTANDING"


async def confirm_operation(
    session: TransactionSession, event: PaymentEvent, *, now: dt.datetime, settings: Any = None
) -> str:
    payload = event.payload
    reference = payload.get("provider_reference") or payload.get("payment_id")
    key = payload.get("operation_key")
    operation = None
    if key:
        operation = await session.scalar(
            select(PaymentOperation).where(PaymentOperation.operation_key == key)
        )
    if operation is None and reference:
        operation = await session.scalar(
            select(PaymentOperation).where(
                PaymentOperation.provider == event.provider,
                PaymentOperation.provider_reference == reference,
            )
        )
    if operation is None:
        return "unresolved"
    _, assignment, tranche = await lock_tranche(session, operation.tranche_id)
    operation = await session.scalar(
        select(PaymentOperation).where(PaymentOperation.id == operation.id).with_for_update()
    )
    if operation is None:
        return "unresolved"
    if operation.status == "CONFIRMED":
        return "duplicate"
    if operation.status == "FAILED":
        await audit(
            session,
            "payment.operation_late_confirmation",
            operation.id,
            after={"event_type": event.event_type},
        )
        return "unresolved"
    expected = "RELEASE" if event.event_type.startswith("release.") else "REFUND"
    if operation.kind != expected:
        await audit(
            session,
            "payment.operation_identity_conflict",
            operation.id,
            after={"event_type": event.event_type},
        )
        return "ignored"
    call = await session.scalar(
        select(ProviderCall)
        .where(ProviderCall.idempotency_ref == operation.operation_key)
        .with_for_update()
    )
    if event.event_type in {"release.failed", "refund.failed"}:
        code = payload.get("status") or "provider_failed"
        if (
            code in {"known_pre_submit_timeout_no_effect", "invalid_intent", "synthetic_rejection"}
            and not reference
        ):
            operation.status = "FAILED"
            operation.last_error = code
            if call:
                call.status = "failed"
            await derive_status(session, tranche)
        else:
            if operation.status == "REQUESTED":
                operation.status = "SUBMITTED"
                await session.flush()
            operation.status = "UNKNOWN"
            operation.last_error = code
            operation.attempts += 1
            if reference and operation.provider_reference is None:
                operation.provider_reference = reference
            if call:
                call.status = "unknown"
            await audit(session, "payment.operation_uncertain", operation.id, after={"code": code})
            failures = int(
                await session.scalar(
                    select(func.count(PaymentEvent.id)).where(
                        PaymentEvent.provider == event.provider,
                        PaymentEvent.event_type == event.event_type,
                        (PaymentEvent.payload["operation_key"].astext == operation.operation_key)
                        | (
                            PaymentEvent.payload["provider_reference"].astext
                            == operation.provider_reference
                            if operation.provider_reference
                            else PaymentEvent.id == event.id
                        )
                        | (
                            PaymentEvent.payload["payment_id"].astext
                            == operation.provider_reference
                            if operation.provider_reference
                            else PaymentEvent.id == event.id
                        )
                        | (PaymentEvent.id == event.id),
                    )
                )
                or 0
            )
            if failures >= 3:
                from app.modules.payments.funding import admin_alert

                await admin_alert(
                    session,
                    event="stuck_payment",
                    entity_id=tranche.id,
                    now=now,
                    details={
                        "code": "provider_failure_threshold",
                        "operation_id": str(operation.id),
                    },
                )
            delay = (30, 120, 600, 3600, 3600)[min(failures - 1, 4)]
            operation.next_retry_at = now + dt.timedelta(seconds=delay)
            await session.execute(
                insert(OutboxEvent)
                .values(
                    event_key=f"settlement:failure:{operation.id}:{operation.attempts}",
                    event_type="escrow.settlement_requested",
                    aggregate_type="payment_operation",
                    aggregate_id=operation.id,
                    payload={"operation_id": str(operation.id), "lookup": True},
                    next_attempt_at=operation.next_retry_at,
                )
                .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
            )
        return "FAILED" if operation.status == "FAILED" else "UNKNOWN"
    amount = payload.get("amount_paise")
    if not reference and key == operation.operation_key:
        reference = operation.provider_reference
    if (
        type(amount) is not int
        or not 0 < amount <= operation.requested_amount_paise
        or payload.get("currency", "INR") != "INR"
        or not reference
    ):
        return "unresolved"
    try:
        confirmed_at = dt.datetime.fromisoformat(payload["occurred_at"])
        if confirmed_at.tzinfo is None:
            return "unresolved"
    except (KeyError, TypeError, ValueError):
        return "unresolved"
    if event.event_type == "release.allocated":
        if call is None:
            return "unresolved"
        call.response = {
            **(call.response or {}),
            "confirmed": True,
            "provider_reference": reference,
            "confirmed_amount_paise": amount,
            "confirmed_at": confirmed_at.isoformat(),
        }
        await post_confirmed_group(
            session,
            tranche_id=tranche.id,
            assignment_id=assignment.id,
            operation_id=operation.id,
            kind=PostingKind.RELEASE,
            event_key=f"P2:{operation.operation_key}",
            evidence=ConfirmedEvidence(reference, amount, confirmed_at),
            gross_amount_paise=amount,
            phase_evidence=True,
        )
        return "P2"
    if operation.provider_reference is None:
        operation.provider_reference = reference
    elif operation.provider_reference != reference:
        await audit(
            session,
            "payment.operation_reference_variation",
            operation.id,
            after={"event_reference": reference},
        )
        reference = operation.provider_reference
    if operation.status == "REQUESTED":
        operation.status = "SUBMITTED"
        await session.flush()
    operation.status = "CONFIRMED"
    operation.confirmed_amount_paise = amount
    operation.confirmed_at = confirmed_at
    operation.last_error = None
    operation.next_retry_at = None
    if call and call.status not in {"succeeded", "failed"}:
        if call.status == "pending":
            call.status = "submitted"
            await session.flush()
        call.status = "succeeded"
        call.response = {
            **(call.response or {}),
            "confirmed": True,
            "provider_reference": reference,
            "confirmed_amount_paise": amount,
            "confirmed_at": confirmed_at.isoformat(),
            "economic_movement_confirmed": True,
        }
    evidence = ConfirmedEvidence(reference, amount, confirmed_at)
    capture = None
    if operation.kind == "RELEASE":
        allocated = await session.scalar(
            select(LedgerGroup).where(
                LedgerGroup.operation_id == operation.id, LedgerGroup.phase == "P2"
            )
        )
        if allocated is None:
            await post_confirmed_group(
                session,
                tranche_id=tranche.id,
                assignment_id=assignment.id,
                operation_id=operation.id,
                kind=PostingKind.RELEASE,
                event_key=f"P2:{operation.operation_key}",
                evidence=evidence,
                gross_amount_paise=amount,
            )
        await post_confirmed_group(
            session,
            tranche_id=tranche.id,
            assignment_id=assignment.id,
            operation_id=operation.id,
            kind=PostingKind.PAYOUT,
            event_key=f"P3:{operation.operation_key}",
            evidence=evidence,
        )
        tranche.released_to_worker_paise += amount
        tranche.released_at = confirmed_at
        await notify(session, "payment.released", operation.id, assignment.worker_id, now=now)
    else:
        await post_confirmed_group(
            session,
            tranche_id=tranche.id,
            assignment_id=assignment.id,
            operation_id=operation.id,
            kind=PostingKind.REFUND,
            event_key=f"P4:{operation.operation_key}",
            evidence=evidence,
        )
        capture = await session.scalar(
            select(PaymentCapture).where(PaymentCapture.id == operation.capture_id)
        )
        if capture is None or capture.disposition == "APPLIED":
            tranche.refunded_to_employer_paise += amount
            tranche.refunded_at = confirmed_at
        await notify(
            session, "payment.refund_issued", operation.id, assignment.employer_id, now=now
        )
    await derive_status(session, tranche)
    if capture is None or capture.disposition == "APPLIED":
        await sync_work_payment(session, tranche, now=now, settings=settings)
    await _sync_dispute_settlement(session, call, operation)
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=f"provider-settlement:{operation.id}",
            event_type="escrow.provider_settlement_record",
            aggregate_type="payment_operation",
            aggregate_id=operation.id,
            payload={"operation_id": str(operation.id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )
    if operation.kind == "RELEASE" and amount < operation.requested_amount_paise:
        await reserve(
            session,
            tranche_id=tranche.id,
            kind="REFUND",
            amount_paise=operation.requested_amount_paise - amount,
            occurrence=f"partial-confirmation:{operation.id}",
            actor_id=None,
            now=now,
            capture_id=operation.capture_id,
        )
    return "CONFIRMED"


async def retry_operation(
    session: TransactionSession, operation_id: uuid.UUID, *, actor: uuid.UUID, now: dt.datetime
) -> list[PaymentOperation]:
    operation = await session.scalar(
        select(PaymentOperation).where(PaymentOperation.id == operation_id)
    )
    if operation is None:
        raise NotFound()
    _, _, tranche = await lock_tranche(session, operation.tranche_id)
    operation = await session.scalar(
        select(PaymentOperation).where(PaymentOperation.id == operation_id).with_for_update()
    )
    if operation is None:
        raise NotFound()
    if operation.status in {"SUBMITTED", "UNKNOWN"}:
        await session.execute(
            insert(OutboxEvent)
            .values(
                event_key=f"settlement:lookup:{operation.id}:{operation.attempts}",
                event_type="escrow.settlement_requested",
                aggregate_type="payment_operation",
                aggregate_id=operation.id,
                payload={"operation_id": str(operation.id), "lookup": True},
                next_attempt_at=now,
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        )
        return [operation]
    if operation.status != "FAILED" or operation.last_error not in {
        "synthetic_rejection",
        "known_pre_submit_timeout_no_effect",
        "invalid_intent",
    }:
        raise Conflict(details={"reason": "financial_operation_not_retryable"})
    capture = await session.scalar(
        select(PaymentCapture).where(PaymentCapture.id == operation.capture_id)
    )
    if capture is None:
        raise Conflict(details={"reason": "capture_required"})
    return await reserve(
        session,
        tranche_id=tranche.id,
        kind=operation.kind,
        amount_paise=operation.requested_amount_paise,
        occurrence=f"retry:{operation.id}",
        actor_id=actor,
        now=now,
        capture_id=capture.id,
        unexpected=capture.disposition != "APPLIED",
    )


# Preserve the short import name without permitting a second settlement
# implementation to diverge from the dispatcher and its operation-level guards.
confirm = confirm_operation
