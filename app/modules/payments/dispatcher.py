"""Payment outbox: durable pre-submit state, external I/O, fenced completion."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import NotFound, ServiceUnavailable
from app.core.uow import TransactionSession
from app.db.models.payments import (
    FundingOrder,
    PaymentAccount,
    PaymentCapture,
    PaymentEvent,
    PaymentOperation,
    PaymentProviderAttempt,
    ProviderCall,
)
from app.db.models.trust_ops import OutboxEvent
from app.modules.payments.funding import audit, lock_tranche, notify
from app.modules.payments.providers.factory import provider_for
from app.modules.payments.providers.protocol import PaymentIntent, ProviderEvidence, ProviderOutcome
from app.modules.payments.settlement import derive_status


async def _attempt(
    session: TransactionSession,
    key: str,
    number: int,
    request: dict[str, Any],
    evidence: ProviderEvidence,
) -> None:
    statement = (
        insert(PaymentProviderAttempt)
        .values(
            operation_key=key,
            attempt_no=number,
            provider="mock",
            request=request,
            outcome=evidence.outcome.value,
            provider_reference=evidence.provider_reference,
        )
        .on_conflict_do_nothing(
            index_elements=[PaymentProviderAttempt.operation_key, PaymentProviderAttempt.attempt_no]
        )
    )
    await session.execute(statement)


async def prepare(
    session: TransactionSession, event: Any, now: dt.datetime
) -> dict[str, Any] | None:
    if event.event_type == "escrow.provider_settlement_record":
        operation = await session.scalar(
            select(PaymentOperation).where(PaymentOperation.id == event.aggregate_id)
        )
        if operation is None or operation.status != "CONFIRMED" or not operation.confirmed_at:
            return None
        return {
            "kind": "settlement_record",
            "reference": operation.provider_reference,
            "amount": operation.confirmed_amount_paise,
            "operation_kind": operation.kind.lower(),
            "status": "settled" if operation.kind == "RELEASE" else "processed",
            "date": operation.confirmed_at.astimezone(
                dt.timezone(dt.timedelta(hours=5, minutes=30))
            ).date(),
        }
    if event.event_type == "escrow.provider_capture_record":
        capture = await session.scalar(
            select(PaymentCapture).where(PaymentCapture.id == event.aggregate_id)
        )
        if capture is None or capture.captured_at is None:
            return None
        return {
            "kind": "capture_record",
            "reference": capture.provider_payment_id,
            "amount": capture.actual_paise,
            "date": capture.captured_at.astimezone(
                dt.timezone(dt.timedelta(hours=5, minutes=30))
            ).date(),
        }
    if event.event_type == "escrow.hold_requested":
        call = await session.scalar(
            select(ProviderCall)
            .where(
                ProviderCall.tranche_id == event.aggregate_id,
                ProviderCall.operation == "hold",
                ProviderCall.idempotency_ref == event.event_key,
            )
            .with_for_update()
        )
        if call is None or call.status in {"succeeded", "failed"}:
            return None
        call.attempts += 1
        call.status = "submitted"
        return {
            "kind": "hold",
            "key": call.idempotency_ref,
            "call": call.id,
            "attempt": call.attempts,
            "request": call.request,
        }
    if event.event_type == "escrow.checkout_requested":
        order = await session.scalar(
            select(FundingOrder).where(FundingOrder.id == event.aggregate_id)
        )
        if order is None:
            raise NotFound(details={"reason": "funding_order_missing"})
        _, assignment, _ = await lock_tranche(session, order.tranche_id)
        order = await session.scalar(
            select(FundingOrder).where(FundingOrder.id == event.aggregate_id).with_for_update()
        )
        if order is None or order.status not in {"REQUESTED", "READY", "OPEN"}:
            return None
        if now >= order.expires_at:
            order.status = "EXPIRED"
            return None
        if assignment.payment_mode != "ESCROW" or assignment.provider != "mock":
            raise ServiceUnavailable(details={"reason": "mock_escrow_required"})
        call = await session.scalar(
            select(ProviderCall)
            .where(ProviderCall.idempotency_ref == f"checkout:{order.id}")
            .with_for_update()
        )
        if call is None:
            raise NotFound(details={"reason": "provider_call_missing"})
        if call.status == "succeeded":
            return None
        if call.status in {"submitted", "unknown"}:
            call.attempts += 1
            return {
                "kind": "checkout_lookup",
                "key": call.idempotency_ref,
                "call": call.id,
                "order": order.id,
                "attempt": call.attempts,
                "request": call.request,
                "reference": (call.response or {}).get("provider_reference"),
            }
        call.attempts += 1
        call.status = "submitted"
        return {
            "kind": "checkout",
            "key": call.idempotency_ref,
            "call": call.id,
            "order": order.id,
            "amount": order.expected_paise,
            "attempt": call.attempts,
            "request": call.request,
        }

    operation = await session.scalar(
        select(PaymentOperation).where(PaymentOperation.id == event.aggregate_id)
    )
    if operation is None:
        raise NotFound(details={"reason": "payment_operation_missing"})
    _, assignment, _ = await lock_tranche(session, operation.tranche_id)
    operation = await session.scalar(
        select(PaymentOperation).where(PaymentOperation.id == operation.id).with_for_update()
    )
    if operation is None or operation.status in {"CONFIRMED", "FAILED"}:
        return None
    if assignment.provider != "mock":
        raise ServiceUnavailable(details={"reason": "mock_escrow_required"})
    call = await session.scalar(
        select(ProviderCall)
        .where(ProviderCall.idempotency_ref == operation.operation_key)
        .with_for_update()
    )
    if call is None:
        raise NotFound(details={"reason": "provider_call_missing"})
    if call.status == "succeeded":
        return None
    if (
        call.status == "submitted"
        and operation.status == "SUBMITTED"
        and operation.provider_reference
        and not event.payload.get("lookup")
    ):
        return None
    resubmit = bool(
        event.payload.get("resubmit")
        and not operation.provider_reference
        and not (call.response or {}).get("provider_reference")
    )
    if call.status in {"submitted", "unknown"} and not resubmit:
        call.attempts += 1
        return {
            "kind": "settlement_lookup",
            "key": call.idempotency_ref,
            "call": call.id,
            "operation": operation.id,
            "attempt": call.attempts,
            "request": call.request,
            "reference": (call.response or {}).get("provider_reference")
            or operation.provider_reference,
        }
    if operation.kind == "RELEASE":
        account = await session.scalar(
            select(PaymentAccount).where(
                PaymentAccount.user_id == assignment.worker_id, PaymentAccount.provider == "mock"
            )
        )
        if account is None or account.kyc_status != "verified" or account.verified_at is None:
            from app.modules.payments.funding import admin_alert
            from app.modules.payments.handlers import request_hold

            await notify(
                session, "payment.failed_needs_action", operation.id, assignment.worker_id, now=now
            )
            await admin_alert(
                session,
                event="stuck_payment",
                entity_id=operation.tranche_id,
                now=now,
                details={"code": "provider_verified_payout_account_required"},
            )
            _, _, tranche = await lock_tranche(session, operation.tranche_id)
            operation.last_error = "provider_verified_payout_account_required"
            await request_hold(session, tranche, now)
            return {"kind": "defer", "until": now + dt.timedelta(minutes=5)}
        scope = account.provider_account_id
    else:
        capture = await session.scalar(
            select(PaymentCapture).where(PaymentCapture.id == operation.capture_id)
        )
        order = (
            await session.scalar(
                select(FundingOrder).where(FundingOrder.id == capture.funding_order_id)
            )
            if capture
            else None
        )
        if capture is None or order is None or not order.provider_order_id:
            raise ServiceUnavailable(
                details={"reason": "original_funding_order_reference_required"}
            )
        scope = f"funding-order:{order.provider_order_id}:capture:{capture.provider_payment_id}"
    call.attempts += 1
    if call.status == "pending":
        call.status = "submitted"
    if operation.status == "REQUESTED":
        operation.status = "SUBMITTED"
    operation.attempts += 1
    return {
        "kind": "settlement",
        "key": call.idempotency_ref,
        "call": call.id,
        "operation": operation.id,
        "amount": operation.requested_amount_paise,
        "operation_kind": operation.kind,
        "scope": scope,
        "attempt": call.attempts,
        "request": call.request,
        "resubmit": resubmit,
    }


async def external(action: dict[str, Any], settings: Any, clock: Any = None) -> ProviderEvidence:
    provider = provider_for(settings, clock)
    if action["kind"] in {"capture_record", "settlement_record"}:
        provider.record_transaction(
            action["reference"],
            amount_paise=action["amount"],
            kind=action.get("operation_kind", "capture"),
            status=action.get("status", "captured"),
            on_date=action["date"],
        )
        return ProviderEvidence(
            ProviderOutcome.ACCEPTED, action["reference"], "synthetic_transaction_recorded"
        )
    if action["kind"] == "hold":
        return await provider.set_hold(
            action["key"],
            hold_until=dt.datetime.fromisoformat(action["request"]["hold_until"]),
            cap_until=dt.datetime.fromisoformat(action["request"]["cap_until"]),
        )
    if action["kind"] == "checkout":
        return await provider.create_order(action["key"], action["amount"])
    if action["kind"] in {"checkout_lookup", "settlement_lookup"}:
        reference = action.get("reference")
        if not reference:
            reference = provider.reference_for_operation(action["key"])
        if not reference:
            return ProviderEvidence(ProviderOutcome.UNKNOWN, None, "provider_reference_missing")
        return await provider.lookup(reference)
    intent = PaymentIntent(
        operation_key=action["key"],
        kind=action["operation_kind"].lower(),
        amount_paise=action["amount"],
        currency="INR",
        provider_account_id=action["scope"],
        environment=settings.app_env.value,
        fingerprint=action["key"],
    )
    return await provider.submit(intent)


async def finish(
    session: TransactionSession,
    event: Any,
    action: dict[str, Any],
    evidence: ProviderEvidence,
    now: dt.datetime,
) -> None:
    if action["kind"] in {"capture_record", "settlement_record"}:
        return
    call = await session.scalar(
        select(ProviderCall).where(ProviderCall.id == action["call"]).with_for_update()
    )
    if call is None or call.attempts != action["attempt"]:
        return
    await _attempt(session, call.idempotency_ref, call.attempts, call.request, evidence)
    call.response = {
        "outcome": evidence.outcome.value,
        "response_code": evidence.response_code,
        "provider_reference": evidence.provider_reference,
        "economic_movement_confirmed": False,
    }
    if action["kind"] == "hold":
        call.status = "succeeded" if evidence.outcome is ProviderOutcome.ACCEPTED else "failed"
        if evidence.outcome is ProviderOutcome.ACCEPTED:
            from app.db.models.payments import EscrowTranche

            tranche = await session.scalar(
                select(EscrowTranche).where(EscrowTranche.id == call.tranche_id).with_for_update()
            )
            if tranche is not None:
                from app.db.models.jobs import BookingAssignment
                from app.db.models.trust_ops import ScheduledAction
                from app.modules.scheduler import service as scheduler

                assignment = await session.scalar(
                    select(BookingAssignment).where(BookingAssignment.id == tranche.assignment_id)
                )
                warning = int(
                    (assignment.terms_snapshot if assignment else {}).get(
                        "hold_warning_seconds", 86400
                    )
                )
                tranche.hold_until = dt.datetime.fromisoformat(call.request["hold_until"])
                due = tranche.hold_until - dt.timedelta(seconds=warning)
                previous = await session.scalar(
                    select(ScheduledAction)
                    .where(
                        ScheduledAction.action_type == "HOLD_EXPIRY_WARNING",
                        ScheduledAction.entity_id == tranche.id,
                    )
                    .order_by(ScheduledAction.generation.desc())
                    .limit(1)
                )
                if previous is not None and previous.status == "pending":
                    await scheduler.reschedule(
                        session,
                        action_type="HOLD_EXPIRY_WARNING",
                        entity_id=tranche.id,
                        run_at=due,
                        reason="provider_hold_extended",
                        now=now,
                    )
                else:
                    await scheduler.schedule(
                        session,
                        action_type="HOLD_EXPIRY_WARNING",
                        entity_type="escrow_tranche",
                        entity_id=tranche.id,
                        generation=(previous.generation + 1 if previous else 1),
                        run_at=due,
                    )
        if evidence.outcome is not ProviderOutcome.ACCEPTED:
            from app.modules.payments.funding import admin_alert

            await admin_alert(
                session,
                event="hold_expiry_warning",
                entity_id=call.tranche_id,
                now=now,
                details={"code": evidence.response_code},
            )
            await audit(
                session,
                "payment.hold_extension_unavailable",
                call.tranche_id,
                after={"code": evidence.response_code, "admin_alert": True},
            )
        return
    if action["kind"] in {"checkout", "checkout_lookup"}:
        order = await session.scalar(
            select(FundingOrder).where(FundingOrder.id == action["order"]).with_for_update()
        )
        if order is None or order.status not in {"REQUESTED", "READY", "OPEN"}:
            return
        if evidence.outcome is ProviderOutcome.ACCEPTED and evidence.provider_reference:
            call.status = "succeeded"
            order.provider_order_id = evidence.provider_reference
            order.status = "READY"
            order.updated_at = now
            await audit(
                session,
                "payment.checkout_created",
                order.id,
                after={"provider_order_id": evidence.provider_reference},
            )
        elif evidence.outcome is ProviderOutcome.REJECTED and evidence.response_code in {
            "invalid_intent",
            "synthetic_rejection",
            "known_pre_submit_timeout_no_effect",
        }:
            call.status = "failed"
            order.status = "FAILED"
        else:
            call.status = "unknown"
            if call.attempts < 6:
                await session.execute(
                    insert(OutboxEvent)
                    .values(
                        event_key=f"checkout:lookup:{order.id}:{call.attempts}",
                        event_type="escrow.checkout_requested",
                        aggregate_type="funding_order",
                        aggregate_id=order.id,
                        payload={"order_id": str(order.id)},
                        next_attempt_at=now
                        + dt.timedelta(
                            seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
                        ),
                    )
                    .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
                )
        return
    operation = await session.scalar(
        select(PaymentOperation).where(PaymentOperation.id == action["operation"]).with_for_update()
    )
    if operation is None or operation.status in {"CONFIRMED", "FAILED"}:
        return
    if evidence.provider_reference:
        if (
            operation.provider_reference
            and operation.provider_reference != evidence.provider_reference
        ):
            await audit(
                session,
                "payment.operation_reference_variation",
                operation.id,
                after={"event_reference": evidence.provider_reference},
            )
        else:
            operation.provider_reference = evidence.provider_reference
    if (
        action["kind"] == "settlement_lookup"
        and evidence.response_code == "provider_reference_missing"
    ):
        # The mock's status oracle found no effect for this stable key. A crash
        # before submit (or a known-no-effect timeout) can safely retry that
        # same key; UNKNOWN remains reserved until final provider evidence.
        if call.attempts < 6:
            operation.next_retry_at = now + dt.timedelta(
                seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
            )
            await session.execute(
                insert(OutboxEvent)
                .values(
                    event_key=f"settlement:resubmit:{operation.id}:{call.attempts}",
                    event_type="escrow.settlement_requested",
                    aggregate_type="payment_operation",
                    aggregate_id=operation.id,
                    payload={"operation_id": str(operation.id), "resubmit": True},
                    next_attempt_at=operation.next_retry_at,
                )
                .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
            )
        return
    if (
        evidence.outcome is ProviderOutcome.REJECTED
        and evidence.provider_reference is None
        and evidence.response_code
        in {"synthetic_rejection", "known_pre_submit_timeout_no_effect", "invalid_intent"}
    ):
        operation.status = "FAILED"
        operation.last_error = evidence.response_code
        call.status = "failed"
        _, _, tranche = await lock_tranche(session, operation.tranche_id)
        await derive_status(session, tranche)
    elif evidence.outcome is ProviderOutcome.ACCEPTED:
        if action["kind"] == "settlement_lookup":
            # Lookup ACK is not final settlement. Keep UNKNOWN reserved and the
            # original reference stable; a signed final webhook can confirm it.
            if call.attempts < 6:
                operation.next_retry_at = now + dt.timedelta(
                    seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
                )
                await session.execute(
                    insert(OutboxEvent)
                    .values(
                        event_key=f"settlement:lookup:{operation.id}:{call.attempts}",
                        event_type="escrow.settlement_requested",
                        aggregate_type="payment_operation",
                        aggregate_id=operation.id,
                        payload={"operation_id": str(operation.id), "lookup": True},
                        next_attempt_at=now
                        + dt.timedelta(
                            seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
                        ),
                    )
                    .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
                )
        else:
            if call.status == "pending":
                call.status = "submitted"
            if operation.status == "REQUESTED":
                operation.status = "SUBMITTED"
            if not action.get("resubmit"):
                operation.last_error = None
            if action.get("resubmit") and call.attempts < 6:
                operation.next_retry_at = now + dt.timedelta(
                    seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
                )
                await session.execute(
                    insert(OutboxEvent)
                    .values(
                        event_key=f"settlement:lookup:{operation.id}:{call.attempts}",
                        event_type="escrow.settlement_requested",
                        aggregate_type="payment_operation",
                        aggregate_id=operation.id,
                        payload={"operation_id": str(operation.id), "lookup": True},
                        next_attempt_at=operation.next_retry_at,
                    )
                    .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
                )
    else:
        call.status = "unknown"
        operation.status = "UNKNOWN"
        operation.last_error = evidence.response_code
        await audit(
            session,
            "payment.provider_uncertain",
            operation.id,
            after={"code": evidence.response_code},
        )
        if call.attempts < 6:
            operation.next_retry_at = now + dt.timedelta(
                seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
            )
            await session.execute(
                insert(OutboxEvent)
                .values(
                    event_key=f"settlement:lookup:{operation.id}:{call.attempts}",
                    event_type="escrow.settlement_requested",
                    aggregate_type="payment_operation",
                    aggregate_id=operation.id,
                    payload={"operation_id": str(operation.id), "lookup": True},
                    next_attempt_at=operation.next_retry_at,
                )
                .on_conflict_do_nothing(index_elements=[OutboxEvent.event_key])
            )


async def uncertain(session: TransactionSession, action: dict[str, Any], now: dt.datetime) -> None:
    call = await session.scalar(
        select(ProviderCall).where(ProviderCall.id == action["call"]).with_for_update()
    )
    if call is None or call.attempts != action["attempt"]:
        return
    call.status = "unknown"
    call.response = {"outcome": "unknown", "response_code": "provider_transport_unknown"}
    if action.get("operation"):
        operation = await session.scalar(
            select(PaymentOperation)
            .where(PaymentOperation.id == action["operation"])
            .with_for_update()
        )
        if operation is not None and operation.status not in {"CONFIRMED", "FAILED"}:
            operation.status = "UNKNOWN"
            operation.last_error = "provider_transport_unknown"
            operation.next_retry_at = now + dt.timedelta(
                seconds=(30, 120, 600, 3600, 3600)[min(call.attempts - 1, 4)]
            )


async def inbox(
    session: TransactionSession, event: Any, now: dt.datetime, settings: Any = None
) -> bool:
    row = await session.scalar(
        select(PaymentEvent).where(PaymentEvent.id == event.aggregate_id).with_for_update()
    )
    if row is None or row.status in {"processed", "ignored"}:
        return True
    row.fencing_token += 1
    row.lease_token = event.lease_token
    row.lease_expires_at = event.lease_expires_at
    if not row.signature_valid:
        row.status = "ignored" if row.status == "received" else "failed"
        return True
    row.status = "processing"
    await session.flush()
    from app.modules.payments.funding import capture, failed
    from app.modules.payments.settlement import confirm_operation

    if row.event_type == "payment.captured":
        outcome = await capture(session, row, now=now, settings=settings)
    elif row.event_type == "payment.failed":
        outcome = await failed(session, row, now=now)
    elif row.event_type in {
        "release.settled",
        "release.failed",
        "release.allocated",
        "refund.processed",
        "refund.failed",
    }:
        # Prompt 15: confirmation may flip a work day to PAID and complete the
        # job (Honour included); thread the caller's settings reader so
        # configured values apply on this path too, not only HTTP/scheduler.
        outcome = await confirm_operation(session, row, now=now, settings=settings)
    else:
        outcome = "ignored"
    if outcome in {"unresolved", "pending"}:
        row.status = "unresolved" if outcome == "unresolved" else "received"
        row.error = "provider_reference_unmatched" if outcome == "unresolved" else None
        if outcome == "unresolved":
            from app.modules.payments.funding import admin_alert

            await admin_alert(
                session,
                event="payment_unmatched",
                entity_id=row.id,
                now=now,
                details={"event_type": row.event_type},
            )
        row.next_attempt_at = now + dt.timedelta(minutes=5)
        row.lease_token = None
        row.lease_expires_at = None
        return False
    row.status = "ignored" if outcome == "ignored" else "processed"
    row.processed_at = now
    row.error = None
    row.lease_token = None
    row.lease_expires_at = None
    return True


async def capture_refund(session: TransactionSession, event: Any, now: dt.datetime) -> None:
    capture = await session.scalar(
        select(PaymentCapture).where(PaymentCapture.id == event.aggregate_id)
    )
    if capture is None:
        raise NotFound(details={"reason": "capture_missing"})
    from app.modules.payments.settlement import reserve

    if capture.disposition not in {"AMOUNT_MISMATCH", "LATE_REFUND_REQUIRED", "UNMATCHED"}:
        return
    await reserve(
        session,
        tranche_id=capture.tranche_id,
        kind="REFUND",
        amount_paise=capture.actual_paise,
        occurrence=f"unexpected:{capture.id}",
        actor_id=None,
        now=now,
        capture_id=capture.id,
        unexpected=True,
    )
