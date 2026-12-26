"""Durable financial-operation intent and conservative synthetic execution.

This module exposes primitives for owning workflows, not public money-movement
routes. Prompt 14 owns when these primitives may be invoked and how confirmed
captures/releases/refunds are applied to workflow state and the ledger.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import AppEnv, Settings
from app.core.errors import Conflict, NotFound, ServiceUnavailable
from app.core.uow import UnitOfWork, assert_no_active_transaction
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    EscrowTranche,
    FundingOrder,
    PaymentAccount,
    PaymentCapture,
    PaymentOperation,
    ProviderCall,
)
from app.modules.payments.providers.mock import SyntheticMockProvider
from app.modules.payments.providers.protocol import (
    PaymentIntent,
    ProviderEvidence,
    ProviderOutcome,
)

_RESERVED = {"REQUESTED", "SUBMITTED", "UNKNOWN"}
_TERMINAL = {"CONFIRMED", "FAILED"}


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _fingerprint(value: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _stable_operation_key(
    *,
    assignment_id: uuid.UUID,
    tranche_id: uuid.UUID,
    capture_id: uuid.UUID,
    kind: str,
    occurrence_key: str,
) -> str:
    identity = "|".join(
        (
            "mokama.financial-operation.v1",
            str(assignment_id),
            str(tranche_id),
            str(capture_id),
            kind,
            occurrence_key,
        )
    )
    return hashlib.sha256(identity.encode()).hexdigest()


async def submit_synthetic_operation(
    sessions: async_sessionmaker[Any],
    *,
    settings: Settings,
    provider: SyntheticMockProvider,
    assignment_id: uuid.UUID,
    tranche_id: uuid.UUID,
    capture_id: uuid.UUID,
    kind: str,
    amount_paise: int,
    occurrence_key: str,
) -> dict[str, Any]:
    """Persist/submit at most once; never equate provider ACK with confirmed movement."""
    if AppEnv(settings.app_env) is AppEnv.PROD:
        raise ServiceUnavailable(details={"reason": "synthetic_financial_execution_disabled"})
    if (
        kind not in {"RELEASE", "REFUND"}
        or amount_paise <= 0
        or not 1 <= len(occurrence_key) <= 160
    ):
        raise Conflict(details={"reason": "financial_operation_intent_invalid"})

    async with UnitOfWork(sessions) as uow:
        assignment = await uow.session.scalar(
            select(BookingAssignment).where(BookingAssignment.id == assignment_id).with_for_update()
        )
        if assignment is None or assignment.payment_mode != "ESCROW":
            raise Conflict(details={"reason": "escrow_assignment_required"})
        tranche = await uow.session.scalar(
            select(EscrowTranche)
            .where(
                EscrowTranche.id == tranche_id,
                EscrowTranche.assignment_id == assignment_id,
                EscrowTranche.payment_mode == "ESCROW",
            )
            .with_for_update()
        )
        if tranche is None:
            raise NotFound()
        capture = await uow.session.scalar(
            select(PaymentCapture)
            .where(
                PaymentCapture.id == capture_id,
                PaymentCapture.tranche_id == tranche_id,
                PaymentCapture.assignment_id == assignment_id,
            )
            .with_for_update()
        )
        if capture is None:
            raise NotFound()
        if capture.disposition != "APPLIED" or capture.captured_at is None:
            raise Conflict(details={"reason": "confirmed_applied_capture_required"})
        if assignment.provider != "mock" or capture.provider != "mock":
            raise ServiceUnavailable(details={"reason": "real_provider_execution_disabled"})
        if kind == "RELEASE":
            account = await uow.session.scalar(
                select(PaymentAccount)
                .where(
                    PaymentAccount.user_id == assignment.worker_id,
                    PaymentAccount.provider == "mock",
                )
                .with_for_update()
            )
            if account is None or account.kyc_status != "verified" or account.verified_at is None:
                raise Conflict(details={"reason": "provider_verified_payout_account_required"})
            provider_account_scope = account.provider_account_id
        else:
            funding_order = await uow.session.scalar(
                select(FundingOrder)
                .where(FundingOrder.id == capture.funding_order_id)
                .with_for_update()
            )
            if funding_order is None or funding_order.provider_order_id is None:
                raise Conflict(details={"reason": "original_funding_order_reference_required"})
            provider_account_scope = (
                f"funding-order:{funding_order.provider_order_id}:"
                f"capture:{capture.provider_payment_id}"
            )

        operation_key = _stable_operation_key(
            assignment_id=assignment_id,
            tranche_id=tranche_id,
            capture_id=capture_id,
            kind=kind,
            occurrence_key=occurrence_key,
        )
        request_identity = {
            "operation_key": operation_key,
            "assignment_id": str(assignment_id),
            "tranche_id": str(tranche_id),
            "capture_id": str(capture_id),
            "kind": kind,
            "amount_paise": amount_paise,
            "currency": "INR",
            "provider": "mock",
            "environment": AppEnv(settings.app_env).value,
            "provider_account_scope": provider_account_scope,
            "occurrence_key": occurrence_key,
        }
        fingerprint = _fingerprint(request_identity)
        operation = await uow.session.scalar(
            select(PaymentOperation)
            .where(PaymentOperation.operation_key == operation_key)
            .with_for_update()
        )
        if operation is not None:
            call = await uow.session.scalar(
                select(ProviderCall).where(ProviderCall.idempotency_ref == operation_key)
            )
            if call is None or call.request.get("fingerprint") != fingerprint:
                raise Conflict(details={"reason": "financial_operation_identity_conflict"})
            return {
                "operation_id": operation.id,
                "operation_key": operation.operation_key,
                "status": operation.status,
                "provider_reference": operation.provider_reference,
                "replayed": True,
                "movement_confirmed": operation.status == "CONFIRMED",
            }

        reserved = await uow.session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                PaymentOperation.status.in_(tuple(_RESERVED)),
                                PaymentOperation.requested_amount_paise,
                            ),
                            (
                                PaymentOperation.status == "CONFIRMED",
                                func.coalesce(PaymentOperation.confirmed_amount_paise, 0),
                            ),
                            else_=0,
                        )
                    ),
                    0,
                )
            ).where(PaymentOperation.tranche_id == tranche_id)
        )
        captured_principal = await uow.session.scalar(
            select(func.coalesce(func.sum(PaymentCapture.actual_paise), 0)).where(
                PaymentCapture.tranche_id == tranche_id,
                PaymentCapture.disposition == "APPLIED",
                PaymentCapture.captured_at.is_not(None),
            )
        )
        capture_reserved = await uow.session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                PaymentOperation.status.in_(tuple(_RESERVED)),
                                PaymentOperation.requested_amount_paise,
                            ),
                            (
                                PaymentOperation.status == "CONFIRMED",
                                func.coalesce(PaymentOperation.confirmed_amount_paise, 0),
                            ),
                            else_=0,
                        )
                    ),
                    0,
                )
            ).where(
                PaymentOperation.tranche_id == tranche_id, PaymentOperation.capture_id == capture_id
            )
        )
        if (
            amount_paise + int(reserved or 0) > int(captured_principal or 0)
            or amount_paise + int(capture_reserved or 0) > capture.actual_paise
        ):
            raise Conflict(details={"reason": "capture_capacity_exceeded"})

        operation = PaymentOperation(
            tranche_id=tranche_id,
            assignment_id=assignment_id,
            capture_id=capture_id,
            kind=kind,
            requested_amount_paise=amount_paise,
            operation_key=operation_key,
            provider="mock",
            status="REQUESTED",
            attempts=0,
        )
        uow.session.raw.add(operation)
        call = ProviderCall(
            tranche_id=tranche_id,
            operation="release" if kind == "RELEASE" else "refund",
            idempotency_ref=operation_key,
            request={**request_identity, "fingerprint": fingerprint},
            status="pending",
            attempts=0,
        )
        uow.session.raw.add(call)
        await uow.session.flush()
        operation_id = operation.id
        call_id = call.id

    # A committed REQUESTED identity is durable before any provider interaction.
    # Mark submitted and commit before the call: a crash after this point is
    # ambiguous and must remain reserved rather than being blindly retried.
    async with UnitOfWork(sessions) as uow:
        operation = await uow.session.scalar(
            select(PaymentOperation).where(PaymentOperation.id == operation_id).with_for_update()
        )
        call = await uow.session.scalar(
            select(ProviderCall).where(ProviderCall.id == call_id).with_for_update()
        )
        if operation is None or call is None:
            raise Conflict(details={"reason": "financial_operation_intent_missing"})
        if operation.status != "REQUESTED" or call.status != "pending":
            return {
                "operation_id": operation.id,
                "operation_key": operation.operation_key,
                "status": operation.status,
                "provider_reference": operation.provider_reference,
                "replayed": True,
                "movement_confirmed": operation.status == "CONFIRMED",
            }
        operation.status = "SUBMITTED"
        operation.attempts += 1
        call.status = "submitted"
        call.attempts += 1
        intent = PaymentIntent(
            operation_key=operation_key,
            kind=kind,
            amount_paise=amount_paise,
            currency="INR",
            provider_account_id=provider_account_scope,
            environment=AppEnv(settings.app_env).value,
            fingerprint=fingerprint,
        )

    assert_no_active_transaction("synthetic payment submission")
    try:
        evidence = await provider.submit(intent)
    except Exception:
        evidence = ProviderEvidence(ProviderOutcome.UNKNOWN, None, "synthetic_transport_unknown")

    async with UnitOfWork(sessions) as uow:
        operation = await uow.session.scalar(
            select(PaymentOperation).where(PaymentOperation.id == operation_id).with_for_update()
        )
        call = await uow.session.scalar(
            select(ProviderCall).where(ProviderCall.id == call_id).with_for_update()
        )
        if operation is None or call is None:
            raise Conflict(details={"reason": "financial_operation_evidence_target_missing"})
        if operation.status in _TERMINAL:
            # A stale response cannot overwrite an already terminal result.
            status = operation.status
        else:
            operation.provider_reference = evidence.provider_reference
            if evidence.outcome is ProviderOutcome.REJECTED and (
                evidence.provider_reference is None
                and evidence.response_code
                in {"synthetic_rejection", "known_pre_submit_timeout_no_effect", "invalid_intent"}
            ):
                operation.status = "FAILED"
                operation.last_error = evidence.response_code[:120]
                call.status = "failed"
            elif evidence.outcome is ProviderOutcome.REJECTED:
                operation.status = "UNKNOWN"
                operation.last_error = evidence.response_code[:120]
                call.status = "unknown"
            elif evidence.outcome is ProviderOutcome.UNSUPPORTED:
                operation.status = "FAILED"
                operation.last_error = "unsupported_provider_capability"
                call.status = "failed"
            elif evidence.outcome in {ProviderOutcome.UNKNOWN, ProviderOutcome.LOST_RESPONSE}:
                operation.status = "UNKNOWN"
                operation.last_error = evidence.response_code[:120]
                call.status = "unknown"
            elif evidence.outcome is ProviderOutcome.ACCEPTED:
                # Provider acknowledgment is not evidence of a completed transfer.
                operation.status = "SUBMITTED"
                operation.last_error = None
                call.status = "succeeded"
            call.response = {
                "outcome": evidence.outcome.value,
                "response_code": evidence.response_code[:120],
                "provider_reference": evidence.provider_reference,
                "economic_movement_confirmed": False,
            }
            status = operation.status
        final_result = {
            "operation_id": operation.id,
            "operation_key": operation.operation_key,
            "status": status,
            "provider_reference": operation.provider_reference,
            "replayed": False,
            "movement_confirmed": status == "CONFIRMED",
        }
    return final_result


async def lookup_synthetic_operation(
    sessions: async_sessionmaker[Any],
    *,
    settings: Settings,
    provider: SyntheticMockProvider,
    operation_id: uuid.UUID,
) -> dict[str, Any]:
    if AppEnv(settings.app_env) is AppEnv.PROD:
        raise ServiceUnavailable(details={"reason": "synthetic_financial_execution_disabled"})
    async with UnitOfWork(sessions) as uow:
        operation = await uow.session.scalar(
            select(PaymentOperation).where(PaymentOperation.id == operation_id)
        )
        if operation is None:
            raise NotFound()
        reference = operation.provider_reference
        current_status = operation.status
    if reference is None:
        return {
            "operation_id": operation_id,
            "status": current_status,
            "provider_status": "unknown",
            "movement_confirmed": current_status == "CONFIRMED",
        }
    assert_no_active_transaction("synthetic payment status lookup")
    evidence = await provider.lookup(reference)
    # A synthetic lookup is evidence only; no transition or ledger effect is applied.
    return {
        "operation_id": operation_id,
        "status": current_status,
        "provider_status": evidence.outcome.value,
        "provider_reference": evidence.provider_reference,
        "movement_confirmed": current_status == "CONFIRMED",
    }
