"""Prompt 14 funding, capture inbox and booking predicate.

All durable intent is committed by the caller; provider I/O is dispatched only
by the outbox worker after its claim transaction has closed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict, NotFound
from app.core.uow import TransactionSession
from app.db.models.identity import AdminUser
from app.db.models.jobs import (
    BookingAssignment,
    Job,
    JobRequest,
    JobStatusEvent,
)
from app.db.models.payments import (
    EscrowTranche,
    FundingOrder,
    PaymentAccount,
    PaymentCapture,
    PaymentEvent,
    PaymentOperation,
    ProviderCall,
)
from app.db.models.trust_ops import AuditLog, OutboxEvent
from app.db.models.work import HourlySession, WorkDay
from app.modules.jobs.state import Transition, occurrence_key
from app.modules.payments.ledger import ConfirmedEvidence, PostingKind, post_confirmed_group
from app.modules.payments.policy import hold_until
from app.modules.scheduler import service as scheduler
from app.modules.work.bootstrap import amount, identity, units


async def notify(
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
            aggregate_type="payment",
            aggregate_id=entity_id,
            payload={"user_id": str(user_id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )


async def audit(
    session: TransactionSession,
    action: str,
    entity_id: uuid.UUID,
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    actor_id: uuid.UUID | None = None,
) -> None:
    session.raw.add(
        AuditLog(
            actor_type="user" if actor_id else "system",
            actor_id=actor_id,
            action=action,
            entity_type="payment",
            entity_id=entity_id,
            before=before,
            after=after,
        )
    )


async def admin_alert(
    session: TransactionSession,
    *,
    event: str,
    entity_id: uuid.UUID,
    now: dt.datetime,
    details: dict[str, Any] | None = None,
) -> None:
    admins = (
        (
            await session.execute(
                select(AdminUser.id).where(
                    AdminUser.role == "super_admin", AdminUser.status == "active"
                )
            )
        )
        .scalars()
        .all()
    )
    for admin_id in admins:
        key = f"{event}:{entity_id}:{admin_id}"
        if details and details.get("code"):
            key += f":{details['code']}"
        exists = await session.scalar(
            select(AuditLog.id).where(
                AuditLog.action == "payment.admin_alert", AuditLog.reason == key
            )
        )
        if exists is None:
            session.raw.add(
                AuditLog(
                    actor_type="system",
                    actor_id=None,
                    action="payment.admin_alert",
                    entity_type="payment",
                    entity_id=entity_id,
                    reason=key,
                    created_at=now,
                    after={"admin_id": str(admin_id), "catalogue_type": event, **(details or {})},
                )
            )


async def lock_assignment(
    session: TransactionSession, assignment_id: uuid.UUID
) -> tuple[Job, BookingAssignment]:
    peek = await session.scalar(
        select(BookingAssignment.job_id).where(BookingAssignment.id == assignment_id)
    )
    if peek is None:
        raise NotFound()
    job = await session.scalar(select(Job).where(Job.id == peek).with_for_update())
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == assignment_id).with_for_update()
    )
    if job is None or assignment is None:
        raise NotFound()
    return job, assignment


async def lock_tranche(
    session: TransactionSession, tranche_id: uuid.UUID
) -> tuple[Job, BookingAssignment, EscrowTranche]:
    peek = (
        await session.execute(
            select(
                EscrowTranche.assignment_id, EscrowTranche.work_day_id, EscrowTranche.session_id
            ).where(EscrowTranche.id == tranche_id)
        )
    ).one_or_none()
    if peek is None:
        raise NotFound()
    job, assignment = await lock_assignment(session, peek.assignment_id)
    if peek.work_day_id is not None:
        await session.scalar(
            select(WorkDay.id).where(WorkDay.id == peek.work_day_id).with_for_update()
        )
    elif peek.session_id is not None:
        await session.scalar(
            select(HourlySession.id).where(HourlySession.id == peek.session_id).with_for_update()
        )
    tranche = await session.scalar(
        select(EscrowTranche).where(EscrowTranche.id == tranche_id).with_for_update()
    )
    if tranche is None:
        raise NotFound()
    return job, assignment, tranche


async def schedule_window(
    session: TransactionSession, *, assignment: BookingAssignment, now: dt.datetime
) -> None:
    await scheduler.schedule(
        session,
        action_type="FUNDING_WINDOW_EXPIRE",
        entity_type="funding_obligation",
        entity_id=assignment.id,
        run_at=assignment.booking_deadline,
    )
    reminder = min(assignment.accepted_at + dt.timedelta(hours=1), assignment.booking_deadline)
    if reminder > now:
        await scheduler.schedule(
            session,
            action_type="FUNDING_REMINDER",
            entity_type="funding_obligation",
            entity_id=assignment.id,
            run_at=reminder,
        )
    await notify(session, "payment.funding_needed", assignment.id, assignment.employer_id, now=now)


async def cancel_action(
    session: TransactionSession, action_type: str, entity_id: uuid.UUID, now: dt.datetime
) -> None:
    try:
        await scheduler.cancel(
            session,
            action_type=action_type,
            entity_id=entity_id,
            reason="funding_state_changed",
            now=now,
        )
    except scheduler.InvalidActionStateError:
        return


async def base_tranches(
    session: TransactionSession, assignment: BookingAssignment, *, now: dt.datetime
) -> list[EscrowTranche]:
    result: list[EscrowTranche] = []
    for index, row in enumerate(await units(session, assignment.id)):
        kind = "day" if isinstance(row, WorkDay) else "hourly"
        deadline = assignment.booking_deadline
        if (
            index > 0
            and assignment.terms_snapshot.get("funding_plan_effective") == "per_day_tranche"
        ):
            deadline = row.scheduled_start_at - dt.timedelta(
                seconds=int(assignment.terms_snapshot["funding_cutoff_before_start_seconds"])
            )
        statement = (
            insert(EscrowTranche)
            .values(
                id=uuid.uuid4(),
                assignment_id=assignment.id,
                payment_mode="ESCROW",
                kind=kind,
                amount_paise=amount(row),
                platform_fee_paise=0,
                gateway_fee_paise=0,
                status="PENDING_FUNDING",
                funding_deadline=deadline,
                created_at=now,
                updated_at=now,
                **identity(row),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    EscrowTranche.assignment_id,
                    EscrowTranche.work_day_id
                    if isinstance(row, WorkDay)
                    else EscrowTranche.session_id,
                    EscrowTranche.kind,
                ],
                index_where=text("kind = 'day'")
                if isinstance(row, WorkDay)
                else text("kind = 'hourly'"),
            )
        )
        await session.execute(statement)
        tranche = await session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.assignment_id == assignment.id,
                EscrowTranche.kind == kind,
                EscrowTranche.work_day_id == row.id
                if isinstance(row, WorkDay)
                else EscrowTranche.session_id == row.id,
            )
        )
        if tranche is None:
            raise Conflict(details={"reason": "base_tranche_missing"})
        result.append(tranche)
    return result


async def required(
    session: TransactionSession, assignment: BookingAssignment
) -> list[EscrowTranche]:
    all_rows = (
        (
            await session.execute(
                select(EscrowTranche).where(
                    EscrowTranche.assignment_id == assignment.id,
                    EscrowTranche.kind.in_(("day", "hourly")),
                )
            )
        )
        .scalars()
        .all()
    )
    work = await units(session, assignment.id)
    ordered = [
        row
        for unit in work
        for row in all_rows
        if (row.work_day_id == unit.id if isinstance(unit, WorkDay) else row.session_id == unit.id)
    ]
    if assignment.terms_snapshot.get("funding_plan_effective") == "per_day_tranche":
        return ordered[:1]
    return ordered


async def funded(session: TransactionSession, assignment: BookingAssignment) -> bool:
    rows = await required(session, assignment)
    work = await units(session, assignment.id)
    needed = (
        1
        if assignment.terms_snapshot.get("funding_plan_effective") == "per_day_tranche"
        else len(work)
    )
    return (
        needed > 0
        and len(rows) == needed
        and all(row.status == "FUNDED" and row.funded_at is not None for row in rows)
    )


async def create_orders(
    session: TransactionSession, *, job_id: uuid.UUID, actor_id: uuid.UUID, now: dt.datetime
) -> dict[str, Any]:
    from app.modules.jobs.service import authorize_employer

    await authorize_employer(session, actor_id)
    job = await session.scalar(
        select(Job).where(Job.id == job_id, Job.employer_id == actor_id).with_for_update()
    )
    if job is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(
            BookingAssignment.job_id == job.id,
            # Prompt 15: once the first arrival moves the assignment to
            # in_progress, later rolling tranches must still be fundable —
            # the capture path already accepts in_progress below.
            BookingAssignment.status.in_(("accepted_awaiting_funding", "booked", "in_progress")),
        )
        .with_for_update()
    )
    if assignment is None or assignment.payment_mode != "ESCROW" or assignment.provider != "mock":
        raise Conflict(details={"reason": "escrow_assignment_required"})
    if now >= assignment.booking_deadline and assignment.status == "accepted_awaiting_funding":
        raise Conflict(details={"reason": "funding_window_expired"})
    account = await session.scalar(
        select(PaymentAccount).where(
            PaymentAccount.user_id == assignment.worker_id, PaymentAccount.provider == "mock"
        )
    )
    if account is None or account.kyc_status != "verified" or account.verified_at is None:
        raise Conflict(details={"reason": "provider_verified_payout_account_required"})
    tranches = await base_tranches(session, assignment, now=now)
    if assignment.status == "accepted_awaiting_funding":
        tranches = await required(session, assignment)
    else:
        candidates = [
            row
            for row in tranches
            if row.status in {"PENDING_FUNDING", "EXPIRED"}
            and row.funding_deadline is not None
            and now < row.funding_deadline
        ]
        tranches = candidates[:1]
    result = []
    for tranche in tranches:
        if tranche.status != "PENDING_FUNDING" and not (
            tranche.status == "EXPIRED"
            and tranche.funding_deadline is not None
            and now < tranche.funding_deadline
        ):
            continue
        result.append(await order_for(session, assignment=assignment, tranche=tranche, now=now))
    return {
        "orders": result,
        "status": "funded"
        if not result and assignment.status == "booked"
        else (
            "ready" if result and all(row["checkout"] is not None for row in result) else "pending"
        ),
    }


async def order_for(
    session: TransactionSession,
    *,
    assignment: BookingAssignment,
    tranche: EscrowTranche,
    now: dt.datetime,
) -> dict[str, Any]:
    from app.modules.payments.tranches import transition

    if (
        tranche.status == "EXPIRED"
        and tranche.funding_deadline is not None
        and now < tranche.funding_deadline
    ):
        await transition(session, tranche, "PENDING_FUNDING")
    if tranche.status != "PENDING_FUNDING":
        raise Conflict(details={"reason": "tranche_not_fundable"})
    if tranche.funding_deadline is not None and now >= tranche.funding_deadline:
        raise Conflict(details={"reason": "tranche_funding_deadline_passed"})
    order = await session.scalar(
        select(FundingOrder)
        .where(
            FundingOrder.tranche_id == tranche.id,
            FundingOrder.status.in_(("REQUESTED", "READY", "OPEN", "PARTIALLY_CAPTURED")),
        )
        .with_for_update()
    )
    if order is None:
        max_attempt = await session.scalar(
            select(func.coalesce(func.max(FundingOrder.attempt_no), 0)).where(
                FundingOrder.tranche_id == tranche.id
            )
        )
        captured = await session.scalar(
            select(func.coalesce(func.sum(PaymentCapture.actual_paise), 0)).where(
                PaymentCapture.tranche_id == tranche.id, PaymentCapture.disposition == "APPLIED"
            )
        )
        remaining = tranche.amount_paise - int(captured or 0)
        if remaining <= 0:
            raise Conflict(details={"reason": "tranche_already_funded"})
        order = FundingOrder(
            tranche_id=tranche.id,
            assignment_id=assignment.id,
            provider="mock",
            attempt_no=int(max_attempt) + 1,
            expected_paise=remaining,
            currency="INR",
            expires_at=min(
                now + dt.timedelta(seconds=int(assignment.terms_snapshot["order_ttl_seconds"])),
                tranche.funding_deadline or assignment.booking_deadline,
            ),
            status="REQUESTED",
            created_at=now,
            updated_at=now,
        )
        session.raw.add(order)
        await session.flush()
        account = await session.scalar(
            select(PaymentAccount).where(
                PaymentAccount.user_id == assignment.worker_id, PaymentAccount.provider == "mock"
            )
        )
        session.raw.add(
            ProviderCall(
                tranche_id=tranche.id,
                operation="create_order",
                idempotency_ref=f"checkout:{order.id}",
                request={
                    "order_id": str(order.id),
                    "amount_paise": remaining,
                    "currency": "INR",
                    "provider_account_id": account.provider_account_id if account else None,
                },
                status="pending",
                attempts=0,
            )
        )
        await session.execute(
            insert(OutboxEvent)
            .values(
                event_key=f"checkout:{order.id}",
                event_type="escrow.checkout_requested",
                aggregate_type="funding_order",
                aggregate_id=order.id,
                payload={"order_id": str(order.id)},
                next_attempt_at=now,
            )
            .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
        )
        await scheduler.schedule(
            session,
            action_type="TRANCHE_FUNDING_EXPIRE",
            entity_type="funding_order",
            entity_id=order.id,
            run_at=order.expires_at,
        )
    return {
        "tranche_id": str(tranche.id),
        "order_id": str(order.id),
        "status": order.status,
        "provider_order_id": order.provider_order_id,
        "checkout": {
            "provider": "mock",
            "order_id": order.provider_order_id,
            "url": f"/dev/mock-provider/pay/{order.provider_order_id}",
        }
        if order.provider_order_id
        else None,
        "status_url": f"/api/v1/payments/tranches/{tranche.id}",
        "breakdown": {
            "wage_paise": tranche.amount_paise,
            "worker_commission_paise": 0,
            "platform_fee_paise": 0,
            "gateway_fee_paise": 0,
            "total_paise": tranche.amount_paise,
        },
    }


async def tranche_view(
    session: TransactionSession, tranche_id: uuid.UUID, actor_id: uuid.UUID
) -> dict[str, Any]:
    tranche = await session.scalar(select(EscrowTranche).where(EscrowTranche.id == tranche_id))
    if tranche is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment).where(BookingAssignment.id == tranche.assignment_id)
    )
    if assignment is None or actor_id not in {assignment.employer_id, assignment.worker_id}:
        raise NotFound()
    order = await session.scalar(
        select(FundingOrder)
        .where(FundingOrder.tranche_id == tranche.id)
        .order_by(FundingOrder.attempt_no.desc())
        .limit(1)
    )
    operations = (
        (
            await session.execute(
                select(PaymentOperation)
                .where(PaymentOperation.tranche_id == tranche.id)
                .order_by(PaymentOperation.created_at, PaymentOperation.id)
            )
        )
        .scalars()
        .all()
    )
    return {
        "id": str(tranche.id),
        "kind": tranche.kind,
        "status": tranche.status,
        "operations": [
            {
                "id": str(row.id),
                "kind": row.kind,
                "status": row.status,
                "requested_amount_paise": row.requested_amount_paise,
                "confirmed_amount_paise": row.confirmed_amount_paise,
                "confirmed_at": row.confirmed_at,
            }
            for row in operations
        ],
        "amount_paise": tranche.amount_paise,
        "released_to_worker_paise": tranche.released_to_worker_paise,
        "refunded_to_employer_paise": tranche.refunded_to_employer_paise,
        "funded_at": tranche.funded_at,
        "funding_deadline": tranche.funding_deadline,
        "hold_until": tranche.hold_until,
        "order": {
            "id": str(order.id),
            "status": order.status,
            "checkout": {
                "provider": "mock",
                "order_id": order.provider_order_id,
                "url": f"/dev/mock-provider/pay/{order.provider_order_id}",
            }
            if order.provider_order_id
            else None,
        }
        if order
        else None,
    }


async def _reported_gateway_fee(
    session: TransactionSession,
    capture: PaymentCapture,
    event: PaymentEvent,
    tranche: EscrowTranche,
) -> None:
    fee = event.payload.get("gateway_fee_paise")
    if not fee:
        return
    if capture.captured_at is None:
        raise Conflict(details={"reason": "gateway_fee_capture_confirmation_required"})
    try:
        await post_confirmed_group(
            session,
            kind=PostingKind.GATEWAY_FEE,
            tranche_id=tranche.id,
            assignment_id=tranche.assignment_id,
            capture_id=capture.id,
            event_key=f"P5:{capture.id}",
            evidence=ConfirmedEvidence(capture.provider_payment_id, fee, capture.captured_at),
            exception_capture=capture.disposition != "APPLIED",
            fee_event=event,
        )
    except Conflict as exc:
        if exc.details.get("reason") not in {
            "gateway_fee_provider_evidence_mismatch",
            "ledger_event_amount_conflict",
        }:
            raise
        await audit(
            session,
            "payment.gateway_fee_conflict",
            event.id,
            after={"capture_id": str(capture.id), "reason": exc.details["reason"]},
        )
        await admin_alert(
            session,
            event="gateway_fee_conflict",
            entity_id=event.id,
            now=capture.captured_at,
            details={"code": "gateway_fee_evidence_conflict", "amount_paise": fee},
        )
        return
    # The tranche field is immutable agreed terms, not provider evidence. P5
    # is the only source of reported gateway fees; never deduct from wages or
    # infer commercial approval from a signed provider report.
    await admin_alert(
        session,
        event="gateway_fee_reported",
        entity_id=capture.id,
        now=capture.captured_at,
        details={"code": "gateway_fee_budget_unapproved", "amount_paise": fee},
    )


async def capture(
    session: TransactionSession, event: PaymentEvent, *, now: dt.datetime, settings: Any = None
) -> str:
    payload = event.payload
    reference = payload.get("order_id") or payload.get("provider_reference")
    if not reference:
        return "unresolved"
    order = await session.scalar(
        select(FundingOrder).where(
            FundingOrder.provider == event.provider, FundingOrder.provider_order_id == reference
        )
    )
    if order is None:
        return "unresolved"
    job, assignment, tranche = await lock_tranche(session, order.tranche_id)
    order = await session.scalar(
        select(FundingOrder).where(FundingOrder.id == order.id).with_for_update()
    )
    if order is None:
        return "unresolved"
    amount_paise = payload.get("amount_paise")
    payment_id = (
        payload.get("payment_id")
        or (payload.get("provider_reference") if payload.get("order_id") else None)
        or payload.get("operation_key")
        or event.provider_event_id
    )
    if (
        type(amount_paise) is not int
        or amount_paise <= 0
        or payload.get("currency", "INR") != "INR"
    ):
        return "unresolved"
    if not payload.get("occurred_at"):
        return "unresolved"
    try:
        occurred = dt.datetime.fromisoformat(payload["occurred_at"])
        if occurred.tzinfo is None:
            return "unresolved"
    except (TypeError, ValueError):
        return "unresolved"
    existing = await session.scalar(
        select(PaymentCapture)
        .where(
            PaymentCapture.provider == event.provider,
            PaymentCapture.provider_payment_id == payment_id,
        )
        .with_for_update()
    )
    if existing is not None:
        if existing.funding_order_id != order.id or existing.actual_paise != amount_paise:
            await audit(
                session,
                "payment.capture_identity_conflict",
                event.id,
                after={"provider_payment_id": payment_id},
            )
        else:
            await _reported_gateway_fee(session, existing, event, tranche)
        return "duplicate"
    current = await session.scalar(
        select(func.coalesce(func.sum(PaymentCapture.actual_paise), 0)).where(
            PaymentCapture.tranche_id == tranche.id, PaymentCapture.disposition == "APPLIED"
        )
    )
    remaining = tranche.amount_paise - int(current or 0)
    account = await session.scalar(
        select(PaymentAccount).where(
            PaymentAccount.user_id == assignment.worker_id,
            PaymentAccount.provider == event.provider,
        )
    )
    account_valid = (
        account is not None
        and account.kyc_status == "verified"
        and account.verified_at is not None
        and payload.get("provider_account_id") == account.provider_account_id
    )
    # A Prompt 15 bonus top-up keeps its own funding deadline from approval.
    # The base wage may already have settled and completed the assignment
    # before the employer funds that bonus, so "completed" must not by itself
    # make an otherwise live top-up capture late. Only top-ups (never base
    # tranches) for approved/paid work days qualify; the order- and
    # tranche-deadline checks below still apply unchanged.
    assignment_allows_capture = assignment.status in {
        "accepted_awaiting_funding",
        "booked",
        "in_progress",
    }
    if (
        not assignment_allows_capture
        and assignment.status == "completed"
        and tranche.kind == "topup"
        and tranche.work_day_id is not None
    ):
        day_status = await session.scalar(
            select(WorkDay.status).where(WorkDay.id == tranche.work_day_id)
        )
        assignment_allows_capture = day_status in {"APPROVED", "AUTO_APPROVED", "PAID"}
    if amount_paise > remaining or (
        amount_paise != remaining
        and not (
            payload.get("status") in {"partial", "partially_captured"} and amount_paise < remaining
        )
    ):
        disposition = "AMOUNT_MISMATCH"
    elif (
        order.status not in {"READY", "OPEN", "PARTIALLY_CAPTURED"}
        or not account_valid
        or not assignment_allows_capture
        # The signed occurrence cannot revive an order/booking that has already
        # expired in this transaction, even if its scheduler is late. Conversely,
        # a backdated event received before expiry must not bypass provider time.
        or (order.expires_at <= occurred or order.expires_at <= now)
        or (
            tranche.funding_deadline is not None
            and (tranche.funding_deadline <= occurred or tranche.funding_deadline <= now)
        )
        or (
            assignment.status == "accepted_awaiting_funding"
            and (assignment.booking_deadline <= occurred or assignment.booking_deadline <= now)
        )
        or tranche.status not in {"PENDING_FUNDING", "FUNDED"}
    ):
        disposition = "LATE_REFUND_REQUIRED"
    else:
        disposition = "APPLIED"
    row = PaymentCapture(
        funding_order_id=order.id,
        tranche_id=tranche.id,
        assignment_id=assignment.id,
        provider=event.provider,
        provider_payment_id=payment_id,
        actual_paise=amount_paise,
        currency="INR",
        captured_at=occurred,
        disposition=disposition,
        provider_payload_hash=payload.get("body_fingerprint"),
    )
    session.raw.add(row)
    await session.flush()
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=f"provider-capture:{row.id}",
            event_type="escrow.provider_capture_record",
            aggregate_type="payment_capture",
            aggregate_id=row.id,
            payload={"capture_id": str(row.id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )
    if disposition != "APPLIED":
        await post_confirmed_group(
            session,
            kind=PostingKind.CAPTURE,
            tranche_id=tranche.id,
            assignment_id=assignment.id,
            capture_id=row.id,
            event_key=f"P1:{row.id}",
            evidence=ConfirmedEvidence(payment_id, amount_paise, occurred),
            exception_capture=True,
        )
        await _reported_gateway_fee(session, row, event, tranche)
        await audit(
            session, "payment.capture_exception", row.id, after={"disposition": disposition}
        )
        await admin_alert(
            session,
            event="payment_capture_exception",
            entity_id=row.id,
            now=now,
            details={"code": disposition},
        )
        await notify(
            session, "payment.failed_needs_action", row.id, assignment.employer_id, now=now
        )
        await enqueue_refund(session, row, now=now)
        return disposition
    await post_confirmed_group(
        session,
        kind=PostingKind.CAPTURE,
        tranche_id=tranche.id,
        assignment_id=assignment.id,
        capture_id=row.id,
        event_key=f"P1:{row.id}",
        evidence=ConfirmedEvidence(payment_id, amount_paise, occurred),
        gross_amount_paise=amount_paise,
    )
    await _reported_gateway_fee(session, row, event, tranche)
    order.status = (
        "CAPTURED"
        if amount_paise + int(current or 0) == tranche.amount_paise
        else "PARTIALLY_CAPTURED"
    )
    if amount_paise + int(current or 0) == tranche.amount_paise:
        from app.modules.payments.tranches import transition

        await transition(session, tranche, "FUNDED")
    if tranche.status == "FUNDED":
        tranche.funded_at = occurred
        end = await tranche_hold_end(session, tranche)
        cap = await hold_cap(session, tranche, assignment)
        if cap is None:
            raise Conflict(details={"reason": "provider_capture_hold_anchor_missing"})
        tranche.hold_until = min(
            hold_until(end, int(assignment.terms_snapshot["hold_buffer_days"])), cap
        )
        await scheduler.schedule(
            session,
            action_type="HOLD_EXPIRY_WARNING",
            entity_type="escrow_tranche",
            entity_id=tranche.id,
            run_at=tranche.hold_until
            - dt.timedelta(seconds=int(assignment.terms_snapshot["hold_warning_seconds"])),
        )
        await cancel_action(session, "TRANCHE_FUNDING_EXPIRE", order.id, now)
        if tranche.kind == "topup":
            # Prompt 15: a bonus top-up funded after approval releases now.
            from app.modules.work.lifecycle import on_topup_funded

            await on_topup_funded(session, tranche, now=now)
    if assignment.status == "accepted_awaiting_funding" and await funded(session, assignment):
        from app.modules.work.bootstrap import bootstrap

        await bootstrap(session, job=job, assignment=assignment, now=now)
        assignment.status = "booked"
        assignment.updated_at = now
        job.status = "BOOKED"
        job.version += 1
        job.updated_at = now
        session.raw.add(
            JobStatusEvent(
                job_id=job.id,
                from_status="ACCEPTED_AWAITING_FUNDING",
                to_status="BOOKED",
                actor_type="system",
                occurrence_key=occurrence_key(Transition.ESCROW_BOOK, job.id, str(assignment.id)),
                reason="funding.confirmed",
                created_at=now,
            )
        )
        await cancel_action(session, "FUNDING_WINDOW_EXPIRE", assignment.id, now)
        await cancel_action(session, "FUNDING_REMINDER", assignment.id, now)
        await notify(
            session, "payment.booking_funded", assignment.id, assignment.employer_id, now=now
        )
        await notify(
            session, "payment.booking_funded", assignment.id, assignment.worker_id, now=now
        )
        from app.modules.payments.handlers import schedule_rolling

        await schedule_rolling(session, assignment, now)
        # Prompt 15: the booking is now active; attendance timers start here.
        from app.modules.work.lifecycle import schedule_activation

        await schedule_activation(session, assignment, now, settings=settings)
        request = await session.scalar(
            select(JobRequest).where(
                JobRequest.job_id == job.id,
                JobRequest.worker_id == assignment.worker_id,
                JobRequest.status == "ACCEPTED",
            )
        )
        if request is not None and assignment.accepted_at - request.sent_at <= dt.timedelta(
            minutes=5
        ):
            from app.modules.honour.service import apply_event
            from app.modules.reference.settings_registry import BY_KEY

            class Defaults:
                async def get(self, key: str) -> Any:
                    return BY_KEY[key].default

            await apply_event(
                session,
                user_id=assignment.worker_id,
                role="worker",
                event_type="fast_accept",
                scope_type="assignment",
                scope_id=str(assignment.id),
                reason="fast_accept",
                actor_type="system",
                actor_id=None,
                now=now,
                settings=settings if settings is not None else Defaults(),
                evidence={
                    "assignment_id": str(assignment.id),
                    "request_id": str(request.id),
                    "booking_confirmed": True,
                    "payment_mode": "ESCROW",
                    "funding_confirmed": True,
                    "payment_reference": str(row.id),
                },
            )
    return "APPLIED"


async def failed(session: TransactionSession, event: PaymentEvent, *, now: dt.datetime) -> str:
    reference = event.payload.get("order_id") or event.payload.get("provider_reference")
    if not reference:
        return "unresolved"
    order = await session.scalar(
        select(FundingOrder).where(
            FundingOrder.provider == event.provider, FundingOrder.provider_order_id == reference
        )
    )
    if order is None:
        return "unresolved"
    _, assignment, tranche = await lock_tranche(session, order.tranche_id)
    order = await session.scalar(
        select(FundingOrder).where(FundingOrder.id == order.id).with_for_update()
    )
    if order is None or order.status in {"CAPTURED", "CANCELLED", "EXPIRED", "FAILED"}:
        return "duplicate"
    order.status = "FAILED"
    order.updated_at = now
    if tranche.status == "PENDING_FUNDING":
        from app.modules.payments.tranches import transition

        await transition(session, tranche, "EXPIRED")
    await cancel_action(session, "TRANCHE_FUNDING_EXPIRE", order.id, now)
    await notify(session, "payment.failed_needs_action", order.id, assignment.employer_id, now=now)
    await audit(session, "payment.order_failed", order.id, after={"status": "FAILED"})
    return "FAILED"


async def hold_cap(
    session: TransactionSession, tranche: EscrowTranche, assignment: BookingAssignment
) -> dt.datetime | None:
    # If the provider reports several captures for this tranche, the earliest
    # applied amount is already held and cannot acquire a fresh provider window.
    first = await session.scalar(
        select(func.min(PaymentCapture.captured_at)).where(
            PaymentCapture.tranche_id == tranche.id, PaymentCapture.disposition == "APPLIED"
        )
    )
    anchor = first or tranche.funded_at
    if anchor is None:
        return None
    return anchor + dt.timedelta(
        days=int(assignment.terms_snapshot.get("provider_max_hold_days", 30))
    )


async def tranche_hold_end(session: TransactionSession, tranche: EscrowTranche) -> dt.datetime:
    row: WorkDay | HourlySession | None
    if tranche.work_day_id is not None:
        row = await session.scalar(select(WorkDay).where(WorkDay.id == tranche.work_day_id))
    else:
        row = await session.scalar(
            select(HourlySession).where(HourlySession.id == tranche.session_id)
        )
    if row is None:
        raise Conflict(details={"reason": "tranche_work_unit_missing"})
    return row.scheduled_end_at


async def enqueue_refund(
    session: TransactionSession, capture_row: PaymentCapture, *, now: dt.datetime
) -> None:
    key = f"refund-unexpected:{capture_row.id}"
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_key=key,
            event_type="escrow.capture_refund",
            aggregate_type="payment_capture",
            aggregate_id=capture_row.id,
            payload={"capture_id": str(capture_row.id)},
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
    )
