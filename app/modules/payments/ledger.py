"""Exact Part F/Part M ledger mappings; no automatic workflow postings."""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from dataclasses import dataclass
from typing import cast

from sqlalchemy import select

from app.core.errors import Conflict, ValidationFailed
from app.core.uow import TransactionSession
from app.db.models.payments import (
    EscrowTranche,
    LedgerEntry,
    LedgerGroup,
    PaymentCapture,
    PaymentEvent,
    PaymentOperation,
    ProviderCall,
)


class PostingKind(enum.StrEnum):
    CAPTURE = "P1"
    RELEASE = "P2"
    PAYOUT = "P3"
    REFUND = "P4"
    GATEWAY_FEE = "P5"


@dataclass(frozen=True, slots=True)
class LedgerLine:
    account: str
    direction: str
    amount_paise: int


@dataclass(frozen=True, slots=True)
class ConfirmedEvidence:
    """Normalized provider-confirmed economic result from an owning workflow."""

    provider_reference: str
    confirmed_amount_paise: int
    confirmed_at: dt.datetime


def exact_part_m_lines(
    kind: PostingKind, *, amount_paise: int, fee_paise: int = 0
) -> tuple[LedgerLine, ...]:
    """Return only the five approved Part M/Part F postings."""
    if type(amount_paise) is not int or amount_paise <= 0:
        raise ValidationFailed(details={"reason": "ledger_amount_must_be_positive_integer_paise"})
    if type(fee_paise) is not int or fee_paise < 0:
        raise ValidationFailed(details={"reason": "ledger_fee_must_be_nonnegative_integer_paise"})
    if kind is PostingKind.CAPTURE:
        if fee_paise:
            raise ValidationFailed(details={"reason": "capture_fee_posting_not_part_of_p1"})
        return (
            LedgerLine("EMPLOYER_PAID_IN", "debit", amount_paise),
            LedgerLine("ESCROW_HELD", "credit", amount_paise),
        )
    if kind is PostingKind.RELEASE:
        if fee_paise > amount_paise:
            raise ValidationFailed(details={"reason": "fee_exceeds_gross_release"})
        lines = [LedgerLine("ESCROW_HELD", "debit", amount_paise)]
        if amount_paise - fee_paise:
            lines.append(LedgerLine("WORKER_PAYABLE", "credit", amount_paise - fee_paise))
        if fee_paise:
            lines.append(LedgerLine("PLATFORM_FEE", "credit", fee_paise))
        return tuple(lines)
    if fee_paise:
        raise ValidationFailed(details={"reason": "fee_not_allowed_for_p3_p4_p5"})
    if kind is PostingKind.PAYOUT:
        return (
            LedgerLine("WORKER_PAYABLE", "debit", amount_paise),
            LedgerLine("WORKER_PAID_OUT", "credit", amount_paise),
        )
    if kind is PostingKind.REFUND:
        return (
            LedgerLine("ESCROW_HELD", "debit", amount_paise),
            LedgerLine("EMPLOYER_REFUNDED", "credit", amount_paise),
        )
    if kind is PostingKind.GATEWAY_FEE:
        return (
            LedgerLine("GATEWAY_FEE", "debit", amount_paise),
            LedgerLine("PLATFORM_FEE_CLEARING", "credit", amount_paise),
        )
    raise ValidationFailed(details={"reason": "unsupported_ledger_mapping"})


async def post_confirmed_group(
    session: TransactionSession,
    *,
    kind: PostingKind,
    tranche_id: uuid.UUID,
    assignment_id: uuid.UUID,
    event_key: str,
    evidence: ConfirmedEvidence,
    capture_id: uuid.UUID | None = None,
    operation_id: uuid.UUID | None = None,
    gross_amount_paise: int | None = None,
    fee_paise: int = 0,
    phase_evidence: bool = False,
    exception_capture: bool = False,
    fee_event: PaymentEvent | None = None,
) -> LedgerGroup:
    """Append and post one balanced group after authoritative workflow confirmation.

    Confirms source identity against persisted provider-confirmed rows before
    appending ledger lines. This primitive refuses synthetic acknowledgements
    and never runs from Prompt 13's mock adapter.
    """
    if not evidence.provider_reference or evidence.confirmed_amount_paise <= 0:
        raise ValidationFailed(details={"reason": "confirmed_provider_evidence_required"})
    if evidence.confirmed_at.tzinfo is None:
        raise ValidationFailed(details={"reason": "confirmed_timestamp_must_be_aware"})
    if kind in {PostingKind.CAPTURE, PostingKind.GATEWAY_FEE, PostingKind.REFUND}:
        expected_source = (
            (capture_id is not None and operation_id is None)
            if kind in {PostingKind.CAPTURE, PostingKind.GATEWAY_FEE}
            else (operation_id is not None and capture_id is None)
        )
    else:
        expected_source = operation_id is not None and capture_id is None
    if not expected_source:
        raise ValidationFailed(details={"reason": "ledger_source_identity_invalid"})
    tranche = await session.scalar(
        select(EscrowTranche)
        .where(
            EscrowTranche.id == tranche_id,
            EscrowTranche.assignment_id == assignment_id,
            EscrowTranche.payment_mode == "ESCROW",
        )
        .with_for_update()
    )
    if tranche is None:
        raise Conflict(details={"reason": "escrow_tranche_source_missing"})
    if kind in {PostingKind.CAPTURE, PostingKind.GATEWAY_FEE}:
        capture = await session.scalar(
            select(PaymentCapture)
            .where(
                PaymentCapture.id == capture_id,
                PaymentCapture.tranche_id == tranche_id,
                PaymentCapture.assignment_id == assignment_id,
            )
            .with_for_update()
        )
        if (
            capture is None
            or (
                capture.disposition != "APPLIED"
                and not (
                    exception_capture
                    and capture.disposition
                    in {"AMOUNT_MISMATCH", "LATE_REFUND_REQUIRED", "UNMATCHED"}
                )
            )
            or capture.captured_at != evidence.confirmed_at
            or capture.provider_payment_id != evidence.provider_reference
            or (
                kind is PostingKind.CAPTURE
                and capture.actual_paise != evidence.confirmed_amount_paise
            )
        ):
            raise Conflict(details={"reason": "capture_confirmation_evidence_mismatch"})
        if kind is PostingKind.GATEWAY_FEE:
            if fee_event is None or not fee_event.signature_valid:
                raise Conflict(details={"reason": "gateway_fee_provider_evidence_required"})
            payload = fee_event.payload
            payment_id = (
                payload.get("payment_id")
                or (payload.get("provider_reference") if payload.get("order_id") else None)
                or payload.get("operation_key")
                or fee_event.provider_event_id
            )
            try:
                occurred = dt.datetime.fromisoformat(payload.get("occurred_at", ""))
            except (TypeError, ValueError):
                occurred = None
            if (
                fee_event.provider != capture.provider
                or fee_event.event_type != "payment.captured"
                or payment_id != capture.provider_payment_id
                or payload.get("amount_paise") != capture.actual_paise
                or type(payload.get("gateway_fee_paise")) is not int
                or payload["gateway_fee_paise"] != evidence.confirmed_amount_paise
                or occurred is None
                or occurred.tzinfo is None
                or occurred != evidence.confirmed_at
            ):
                raise Conflict(details={"reason": "gateway_fee_provider_evidence_mismatch"})
    else:
        operation = await session.scalar(
            select(PaymentOperation)
            .where(
                PaymentOperation.id == operation_id,
                PaymentOperation.tranche_id == tranche_id,
                PaymentOperation.assignment_id == assignment_id,
            )
            .with_for_update()
        )
        expected_kind = "REFUND" if kind is PostingKind.REFUND else "RELEASE"
        if operation is None or operation.kind != expected_kind:
            raise Conflict(details={"reason": "operation_confirmation_evidence_mismatch"})
        if phase_evidence and kind is PostingKind.RELEASE:
            call = await session.scalar(
                select(ProviderCall).where(ProviderCall.idempotency_ref == operation.operation_key)
            )
            if call is None:
                call = await session.scalar(
                    select(ProviderCall).where(
                        ProviderCall.idempotency_ref == f"{operation.operation_key}:P2"
                    )
                )
            response = call.response if call is not None else None
            if (
                not response
                or response.get("confirmed") is not True
                or response.get("provider_reference") != evidence.provider_reference
                or response.get("confirmed_amount_paise") != evidence.confirmed_amount_paise
                or response.get("confirmed_at") != evidence.confirmed_at.isoformat()
            ):
                raise Conflict(details={"reason": "operation_confirmation_evidence_mismatch"})
        elif (
            operation.status != "CONFIRMED"
            or operation.confirmed_at != evidence.confirmed_at
            or operation.provider_reference != evidence.provider_reference
            or operation.confirmed_amount_paise != evidence.confirmed_amount_paise
        ):
            raise Conflict(details={"reason": "operation_confirmation_evidence_mismatch"})

    amount = gross_amount_paise if kind is PostingKind.RELEASE else evidence.confirmed_amount_paise
    if amount is None or (
        kind is not PostingKind.GATEWAY_FEE and evidence.confirmed_amount_paise != amount
    ):
        raise Conflict(details={"reason": "confirmed_amount_does_not_match_posting"})
    if kind is PostingKind.RELEASE and fee_paise != 0:
        raise Conflict(details={"reason": "nonzero_platform_fee_not_enabled"})
    if kind is PostingKind.GATEWAY_FEE and gross_amount_paise is not None:
        raise Conflict(details={"reason": "gateway_fee_is_not_wage_principal"})
    lines = exact_part_m_lines(kind, amount_paise=amount, fee_paise=fee_paise)
    if sum(line.amount_paise for line in lines if line.direction == "debit") != sum(
        line.amount_paise for line in lines if line.direction == "credit"
    ):
        raise ValidationFailed(details={"reason": "ledger_group_unbalanced"})

    existing = await session.scalar(
        select(LedgerGroup).where(LedgerGroup.operation_event_key == event_key).with_for_update()
    )
    if existing is not None:
        expected_capture = capture_id
        if (
            existing.tranche_id != tranche_id
            or existing.assignment_id != assignment_id
            or existing.capture_id != expected_capture
            or existing.operation_id != operation_id
            or existing.status != "posted"
            or existing.phase not in {kind.value, "legacy"}
            or existing.occurred_at != evidence.confirmed_at
        ):
            raise Conflict(details={"reason": "ledger_event_identity_conflict"})
        existing_lines = (
            (
                await session.execute(
                    select(LedgerEntry)
                    .where(LedgerEntry.entry_group_id == existing.id)
                    .order_by(LedgerEntry.line_no)
                )
            )
            .scalars()
            .all()
        )
        actual = tuple(
            (line.account, line.direction, line.amount_paise, line.line_no)
            for line in existing_lines
        )
        expected = tuple(
            (line.account, line.direction, line.amount_paise, line_no)
            for line_no, line in enumerate(lines)
        )
        if actual != expected:
            raise Conflict(details={"reason": "ledger_event_amount_conflict"})
        return cast(LedgerGroup, existing)

    group = LedgerGroup(
        tranche_id=tranche_id,
        assignment_id=assignment_id,
        capture_id=capture_id,
        operation_id=operation_id,
        operation_event_key=event_key,
        phase=kind.value,
        currency="INR",
        reason=f"Part M {kind.value} confirmed financial event",
        status="draft",
        occurred_at=evidence.confirmed_at,
    )
    session.raw.add(group)
    await session.flush()
    for line_no, line in enumerate(lines):
        session.raw.add(
            LedgerEntry(
                entry_group_id=group.id,
                tranche_id=tranche_id,
                account=line.account,
                direction=line.direction,
                amount_paise=line.amount_paise,
                reason=f"Part M {kind.value}",
                line_no=line_no,
            )
        )
    group.status = "posted"
    group.posted_at = evidence.confirmed_at
    await session.flush()
    return group
