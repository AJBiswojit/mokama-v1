"""Payment infrastructure, signed ingress and RECORD_ONLY declarations.

Synthetic ESCROW workflow I/O is dispatched by the outbox; real providers are
not enabled. RECORD_ONLY never asserts provider settlement or moves money.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import AppEnv, Settings
from app.core.errors import Conflict, Forbidden, NotFound, ServiceUnavailable, ValidationFailed
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.enums import AssignmentStatus, PaymentMode
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    ExternalPaymentDeclaration,
    ExternalPaymentRecord,
    PaymentAccount,
    PaymentEvent,
)
from app.db.models.trust_ops import AuditLog, OutboxEvent
from app.db.models.work import HourlySession, WorkDay
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.scheduler import service as scheduler

WEBHOOK_MAX_BYTES = 256 * 1024
WEBHOOK_FRESHNESS_SECONDS = 300
WEBHOOK_DOMAIN = b"mokama.mock-payment-webhook.v1\n"
ECONOMIC_EVENTS = frozenset(
    {
        "payment.captured",
        "payment.failed",
        "release.settled",
        "release.failed",
        "release.allocated",
        "refund.processed",
        "refund.failed",
    }
)


def _outbox(
    session: TransactionSession,
    *,
    event_key: str,
    event_type: str,
    aggregate_id: uuid.UUID,
    user_id: uuid.UUID,
    update_kind: str,
) -> None:
    session.raw.add(
        OutboxEvent(
            event_key=event_key,
            event_type=event_type,
            aggregate_type="external_payment_declaration",
            aggregate_id=aggregate_id,
            payload={"user_id": str(user_id), "update_kind": update_kind},
        )
    )


def _audit(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    session.raw.add(
        AuditLog(
            actor_type="user" if actor_id is not None else "system",
            actor_id=actor_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before=before,
            after=after,
        )
    )


async def payout_account_start(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
    payout_type: str,
    masked_identifier: str,
    now: dt.datetime,
) -> dict[str, Any]:
    # No bank, UPI address, PIN, token, or onboarding secret is accepted/stored.
    account = await session.scalar(
        select(PaymentAccount)
        .where(
            PaymentAccount.user_id == user_id,
            PaymentAccount.provider == "mock",
        )
        .with_for_update()
    )
    if account is None:
        account = PaymentAccount(
            user_id=user_id,
            provider="mock",
            provider_account_id="mock_onboarding_"
            + hashlib.sha256(f"{user_id}:{payout_type}:{masked_identifier}".encode()).hexdigest()[
                :24
            ],
            payout_type=payout_type,
            masked_identifier=masked_identifier,
            kyc_status="pending",
            kyc_reason="provider_onboarding_pending",
        )
        session.raw.add(account)
        await session.flush()
    elif account.payout_type != payout_type or account.masked_identifier != masked_identifier:
        raise Conflict(details={"reason": "payout_account_identity_conflict"})
    # An onboarding acknowledgment is only pending, never verified.
    return payout_account_view(account)


def payout_account_view(account: PaymentAccount) -> dict[str, Any]:
    return {
        "id": account.id,
        "provider": account.provider,
        "payout_type": account.payout_type,
        "masked_identifier": account.masked_identifier,
        "status": account.kyc_status,
        "verified_at": account.verified_at,
    }


async def payout_account_get(
    sessions: async_sessionmaker[AsyncSession],
    *,
    user_id: uuid.UUID,
) -> dict[str, Any] | None:
    result: dict[str, Any] | None = None
    async with UnitOfWork(sessions) as uow:
        account = await uow.session.scalar(
            select(PaymentAccount)
            .where(PaymentAccount.user_id == user_id)
            .order_by(PaymentAccount.created_at.desc())
            .limit(1)
        )
        result = payout_account_view(account) if account else None
    return result


async def payout_account_refresh(
    session: TransactionSession,
    *,
    user_id: uuid.UUID,
) -> dict[str, Any] | None:
    account = await session.scalar(
        select(PaymentAccount)
        .where(
            PaymentAccount.user_id == user_id,
            PaymentAccount.provider == "mock",
        )
        .with_for_update()
    )
    if account is None:
        return None
    # The synthetic adapter has no independent verification oracle. In particular,
    # local onboarding state cannot turn into provider-confirmed verification.
    return payout_account_view(account)


def webhook_signature(secret: str, *, timestamp: str, environment: str, body: bytes) -> str:
    """The approved HMAC-SHA256 mock-only envelope; exact bytes are authenticated."""
    scoped = (
        WEBHOOK_DOMAIN
        + timestamp.encode("ascii")
        + b"\nmock:"
        + environment.encode("ascii")
        + b"\n"
        + body
    )
    return hmac.new(secret.encode("utf-8"), scoped, hashlib.sha256).hexdigest()


def _event_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationFailed(details={"reason": "webhook_json_object_required"})
    allowed = {
        "event_id",
        "event_type",
        "provider_reference",
        "payment_id",
        "order_id",
        "operation_key",
        "provider_account_id",
        "occurred_at",
        "amount_paise",
        "gateway_fee_paise",
        "currency",
        "status",
    }
    if set(value) - allowed or not {"event_id", "event_type"}.issubset(value):
        raise ValidationFailed(details={"reason": "webhook_fields_invalid"})
    if not isinstance(value["event_id"], str) or not 1 <= len(value["event_id"]) <= 200:
        raise ValidationFailed(details={"reason": "webhook_event_identity_invalid"})
    if not isinstance(value["event_type"], str) or not 1 <= len(value["event_type"]) <= 100:
        raise ValidationFailed(details={"reason": "webhook_event_type_invalid"})
    amount = value.get("amount_paise")
    if amount is not None and (type(amount) is not int or amount <= 0):
        raise ValidationFailed(details={"reason": "webhook_amount_invalid"})
    fee = value.get("gateway_fee_paise")
    if "gateway_fee_paise" in value and (
        value["event_type"] != "payment.captured" or type(fee) is not int or fee < 0
    ):
        raise ValidationFailed(details={"reason": "webhook_gateway_fee_invalid"})
    if value.get("currency", "INR") != "INR":
        raise ValidationFailed(details={"reason": "webhook_currency_invalid"})
    for key in (
        "provider_reference",
        "payment_id",
        "order_id",
        "operation_key",
        "provider_account_id",
        "occurred_at",
        "status",
    ):
        item = value.get(key)
        if item is not None and (not isinstance(item, str) or len(item) > 255):
            raise ValidationFailed(details={"reason": "webhook_field_invalid"})
    return value


async def receive_webhook(
    sessions: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    clock: Clock,
    timestamp: str,
    signature: str,
    body: bytes,
) -> dict[str, Any]:
    if AppEnv(settings.app_env) is AppEnv.PROD:
        raise NotFound()
    secret = settings.payment_webhook_secret
    if secret is None:
        raise ServiceUnavailable(details={"reason": "mock_webhook_not_configured"})
    if len(body) > WEBHOOK_MAX_BYTES:
        raise ValidationFailed(details={"reason": "webhook_body_too_large"})
    if not timestamp.isascii() or not timestamp.isdigit() or len(signature) != 64:
        raise Forbidden(details={"reason": "webhook_signature_invalid"})
    try:
        epoch = int(timestamp)
    except ValueError as exc:
        raise Forbidden(details={"reason": "webhook_signature_invalid"}) from exc
    now_epoch = int(clock.now().timestamp())
    if abs(now_epoch - epoch) > WEBHOOK_FRESHNESS_SECONDS:
        raise Forbidden(details={"reason": "webhook_timestamp_stale"})
    expected = webhook_signature(
        secret.get_secret_value(),
        timestamp=timestamp,
        environment=settings.app_env.value,
        body=body,
    )
    if not hmac.compare_digest(expected, signature.lower()):
        raise Forbidden(details={"reason": "webhook_signature_invalid"})
    try:
        decoded = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationFailed(details={"reason": "webhook_json_invalid"}) from exc
    payload = _event_payload(decoded)
    fingerprint = hashlib.sha256(body).hexdigest()
    result: dict[str, Any]
    async with UnitOfWork(sessions) as uow:
        statement = (
            pg_insert(PaymentEvent)
            .values(
                provider="mock",
                provider_event_id=payload["event_id"],
                event_type=payload["event_type"],
                payload={**payload, "body_fingerprint": fingerprint},
                signature_valid=True,
                provider_reference=payload.get("provider_reference"),
                status="received",
            )
            .on_conflict_do_nothing(index_elements=["provider", "provider_event_id"])
        )
        inserted = (
            await uow.session.execute(statement.returning(PaymentEvent.id))
        ).scalar_one_or_none()
        if inserted is not None:
            if payload["event_type"] in ECONOMIC_EVENTS:
                uow.session.raw.add(
                    OutboxEvent(
                        event_key=f"webhook:{inserted}",
                        event_type="escrow.webhook",
                        aggregate_type="payment_event",
                        aggregate_id=inserted,
                        payload={"event_id": str(inserted)},
                        next_attempt_at=clock.now(),
                    )
                )
            result = {"accepted": True, "duplicate": False}
        else:
            existing = await uow.session.scalar(
                select(PaymentEvent)
                .where(
                    PaymentEvent.provider == "mock",
                    PaymentEvent.provider_event_id == payload["event_id"],
                )
                .with_for_update()
            )
            if existing is None:
                raise Conflict(details={"reason": "webhook_identity_race"})
            existing_fingerprint = existing.payload.get("body_fingerprint")
            if existing_fingerprint != fingerprint:
                _audit(
                    uow.session,
                    actor_id=None,
                    action="payment.webhook_identity_conflict",
                    entity_type="payment_event",
                    entity_id=existing.id,
                    before={"body_fingerprint": existing_fingerprint},
                    after={"body_fingerprint": fingerprint},
                )
                result = {"accepted": True, "duplicate": False, "conflict": True}
            else:
                if payload["event_type"] in ECONOMIC_EVENTS and existing.status not in {
                    "processed",
                    "ignored",
                }:
                    outbox = await uow.session.scalar(
                        select(OutboxEvent).where(OutboxEvent.event_key == f"webhook:{existing.id}")
                    )
                    if outbox is not None and outbox.status in {"failed", "processed"}:
                        outbox.status = "pending"
                        outbox.attempts = 0
                        outbox.next_attempt_at = clock.now()
                        outbox.lease_token = None
                        outbox.lease_expires_at = None
                result = {"accepted": True, "duplicate": True}
    return result


def _eligible_obligation(unit: WorkDay | HourlySession) -> int:
    if isinstance(unit, WorkDay):
        if not (
            unit.status in {"APPROVED", "AUTO_APPROVED"}
            and unit.approved_at is not None
            and unit.approved_by is not None
            and unit.work_finished_at is not None
            and unit.payment_state in {"DUE", "PARTIALLY_PAID", "OUTSTANDING"}
        ):
            return 0
        # Pure-row rule (Prompt 13): an unexplained adjustment is not
        # evidence. Prompt 15 adjustments become payable only through the
        # async declaration path below, which requires the matching
        # ExternalPaymentRecord created at approval (accepted proposal or
        # approval-time bonus) — see `_record_backed_due`.
        if unit.wage_adjustment_paise != 0:
            return 0
        return max(0, unit.agreed_wage_paise + unit.wage_adjustment_paise)
    if not (
        unit.status in {"APPROVED", "AUTO_APPROVED"}
        and unit.approved_at is not None
        and unit.approved_by is not None
        and unit.clock_out_at is not None
        and unit.payment_state in {"DUE", "PARTIALLY_PAID", "OUTSTANDING"}
        and unit.final_amount_paise is not None
    ):
        return 0
    return max(0, unit.final_amount_paise)


def _record_backed_due(unit: WorkDay, record: ExternalPaymentRecord) -> int:
    """Prompt 15 adjusted due, trusted only when approval already recorded it.

    The ExternalPaymentRecord is created by the work-approval transition
    under lock (accepted wage proposal or approval-time bonus), so its
    agreed due matching agreed + signed adjustment is the evidence the
    pure-row `_eligible_obligation` guard deliberately cannot see.
    """
    if not (
        unit.status in {"APPROVED", "AUTO_APPROVED"}
        and unit.approved_at is not None
        and unit.approved_by is not None
        and unit.work_finished_at is not None
        and unit.payment_state in {"DUE", "PARTIALLY_PAID", "OUTSTANDING"}
    ):
        return 0
    candidate = max(0, unit.agreed_wage_paise + unit.wage_adjustment_paise)
    return candidate if candidate == record.agreed_due_paise else 0


async def declare_external_payment(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    unit_id: uuid.UUID,
    unit_type: str,
    body: ExternalDeclarationCreate,
    now: dt.datetime,
) -> dict[str, Any]:
    model = WorkDay if unit_type == "work_day" else HourlySession
    # Resolve assignment first and lock in the established job -> assignment -> work-unit order.
    unit0 = await session.scalar(select(model).where(model.id == unit_id))
    if unit0 is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(BookingAssignment.id == unit0.assignment_id)
        .with_for_update()
    )
    if assignment is None or assignment.payment_mode != PaymentMode.RECORD_ONLY.value:
        raise Conflict(details={"reason": "record_only_assignment_required"})
    if assignment.status not in {
        AssignmentStatus.BOOKED.value,
        AssignmentStatus.IN_PROGRESS.value,
        AssignmentStatus.COMPLETED.value,
        # Prompt 15: a cancelled assignment (e.g. after a verified no-show
        # reopen) may still carry approved, worked days whose external
        # obligation survives; late confirmation of that earned wage must
        # remain possible. The due checks below fail closed for units that
        # were never approved/finished.
        AssignmentStatus.CANCELLED.value,
    }:
        raise Conflict(details={"reason": "active_booking_required"})
    # Part M M4: the employer declares payment made; the worker may also
    # report receipt independently. The counterparty then confirms or
    # contests that exact declaration — silence never settles anything.
    if actor_id not in {assignment.employer_id, assignment.worker_id}:
        raise Forbidden(details={"reason": "party_declaration_only"})
    unit = await session.scalar(select(model).where(model.id == unit_id).with_for_update())
    if unit is None or unit.assignment_id != assignment.id:
        raise NotFound()
    records = list(
        (
            await session.execute(
                select(ExternalPaymentRecord)
                .where(
                    ExternalPaymentRecord.work_day_id == unit_id
                    if unit_type == "work_day"
                    else ExternalPaymentRecord.session_id == unit_id
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    # Primary obligation first, then cancellation supplements in creation
    # order: declarations drain the primary balance before a supplement.
    records.sort(key=lambda r: (0 if r.kind == "primary" else 1, r.created_at, str(r.id)))
    primary = records[0] if records and records[0].kind == "primary" else None
    record = primary
    # A contested record blocks new declarations with its own reason, ahead
    # of the due computation (contesting also mirrors CONTESTED onto the
    # unit, which the pure eligibility rule treats as not currently due).
    if any(r.state == "CONTESTED" for r in records):
        raise Conflict(details={"reason": "external_payment_record_contested"})
    due = _eligible_obligation(unit)
    total_agreed = sum(int(r.agreed_due_paise) for r in records)
    if records and isinstance(unit, HourlySession):
        # D-16-O: a cancellation may authorize an obligation above the earned
        # wage. Only the append-only evidence written inside that transition can
        # back it, and the records (primary plus any supplement) must match it
        # exactly in total.
        from app.modules.work.hourly_lifecycle import cancellation_obligation_paise

        authorized = await cancellation_obligation_paise(session, unit.id)
        if authorized and total_agreed == authorized and authorized >= due:
            due = authorized
    if due <= 0 and isinstance(unit, WorkDay) and primary is not None:
        due = _record_backed_due(unit, primary)
    if due <= 0:
        raise Conflict(details={"reason": "earned_payable_obligation_required"})
    if records:
        if total_agreed != due:
            raise Conflict(details={"reason": "obligation_amount_changed"})
        record = next((r for r in records if r.balance_paise > 0), primary)
        assert record is not None
    else:
        record = ExternalPaymentRecord(
            assignment_id=assignment.id,
            work_day_id=unit_id if unit_type == "work_day" else None,
            session_id=unit_id if unit_type == "session" else None,
            agreed_due_paise=due,
            balance_paise=due,
            state="OUTSTANDING",
            kind="primary",
            occurrence_key=None,
        )
        session.raw.add(record)
        await session.flush()
    pending = await session.scalar(
        select(ExternalPaymentDeclaration)
        .where(
            ExternalPaymentDeclaration.record_id == record.id,
            ExternalPaymentDeclaration.status == "PENDING",
        )
        .with_for_update()
    )
    if pending is not None:
        raise Conflict(details={"reason": "pending_declaration_exists"})
    if body.amount_paise > record.balance_paise:
        raise Conflict(details={"reason": "declaration_exceeds_outstanding_balance"})
    expires_at = now + dt.timedelta(hours=24)
    declaration = ExternalPaymentDeclaration(
        record_id=record.id,
        declared_by=actor_id,
        amount_paise=body.amount_paise,
        method=body.method,
        masked_reference=body.masked_reference,
        declaration_key="external-declaration:v1:" + str(uuid.uuid4()),
        declared_at=now,
        status="PENDING",
        expires_at=expires_at,
    )
    session.raw.add(declaration)
    await session.flush()
    await scheduler.schedule(
        session,
        action_type="EXTERNAL_DECLARATION_EXPIRE",
        entity_type="external_payment_declaration",
        entity_id=declaration.id,
        run_at=expires_at,
        payload={"declaration_id": str(declaration.id), "expires_at": expires_at.isoformat()},
    )
    _audit(
        session,
        actor_id=actor_id,
        action="payment.external_declaration_created",
        entity_type="external_payment_declaration",
        entity_id=declaration.id,
        before=None,
        after={"status": "PENDING", "method": body.method},
    )
    counterparty_id = (
        assignment.employer_id if actor_id == assignment.worker_id else assignment.worker_id
    )
    _outbox(
        session,
        event_key=f"external-declaration:{declaration.id}:declared:{counterparty_id}",
        event_type="external_payment.declared",
        aggregate_id=declaration.id,
        user_id=counterparty_id,
        update_kind="declared",
    )
    return declaration_view(declaration)


def declaration_view(row: ExternalPaymentDeclaration) -> dict[str, Any]:
    return {
        "id": row.id,
        "amount_paise": row.amount_paise,
        "method": row.method,
        "masked_reference": row.masked_reference,
        "status": row.status,
        "declared_at": row.declared_at,
        "expires_at": row.expires_at,
    }


async def respond_external_payment(
    session: TransactionSession,
    *,
    actor_id: uuid.UUID,
    declaration_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
    settings: Any = None,
) -> dict[str, Any]:
    declaration = await session.scalar(
        select(ExternalPaymentDeclaration).where(ExternalPaymentDeclaration.id == declaration_id)
    )
    if declaration is None:
        raise NotFound()
    record_ref = await session.scalar(
        select(ExternalPaymentRecord).where(ExternalPaymentRecord.id == declaration.record_id)
    )
    if record_ref is None:
        raise NotFound()
    assignment = await session.scalar(
        select(BookingAssignment)
        .where(BookingAssignment.id == record_ref.assignment_id)
        .with_for_update()
    )
    if assignment is None:
        raise Forbidden(details={"reason": "counterparty_response_only"})
    # Only the declarer's counterparty may respond: the worker answers an
    # employer declaration; the employer acknowledges or contests a worker's
    # independent receipt report (Part M M4).
    expected_responder = (
        assignment.worker_id
        if declaration.declared_by == assignment.employer_id
        else assignment.employer_id
    )
    if actor_id != expected_responder:
        raise Forbidden(details={"reason": "counterparty_response_only"})
    record = await session.scalar(
        select(ExternalPaymentRecord)
        .where(ExternalPaymentRecord.id == declaration.record_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if record is None or record.assignment_id != assignment.id:
        raise NotFound()
    declaration = await session.scalar(
        select(ExternalPaymentDeclaration)
        .where(ExternalPaymentDeclaration.id == declaration_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if declaration is None or declaration.declared_by == actor_id:
        raise Forbidden(details={"reason": "self_confirmation_forbidden"})
    if (
        declaration.status != "PENDING"
        or declaration.expires_at is None
        or now >= declaration.expires_at
    ):
        raise Conflict(details={"reason": "declaration_not_respondable"})
    before = declaration.status
    declaration.status = "CONFIRMED" if decision == "confirm" else "CONTESTED"
    declaration.responded_at = now
    declaration.responded_by = actor_id
    if decision == "confirm":
        if declaration.amount_paise > record.balance_paise:
            raise Conflict(details={"reason": "receipt_exceeds_outstanding_balance"})
        record.confirmed_total_paise += declaration.amount_paise
        record.balance_paise -= declaration.amount_paise
        record.version += 1
        record.state = "SETTLED" if record.balance_paise == 0 else "PARTIALLY_PAID"
    else:
        record.state = "CONTESTED"
        record.version += 1
    # Prompt 15: mirror the confirmed facts onto the work unit. Full worker
    # confirmation settles the obligation and (for daily units) flips the
    # day to PAID inside the work lifecycle; silence never settles anything.
    unit_model = WorkDay if record.work_day_id is not None else HourlySession
    unit_id = record.work_day_id or record.session_id
    unit = None
    if unit_id is not None:
        unit = await session.scalar(select(unit_model).where(unit_model.id == unit_id))
    if unit is not None and unit.payment_state != "WAIVED_BY_VALID_DECISION":
        settled_all = False
        if decision == "confirm":
            # The unit settles only when EVERY record for it (primary plus
            # any cancellation supplement) has zero balance; confirming one
            # record while a supplement remains outstanding is partial.
            siblings = list(
                (
                    await session.execute(
                        select(ExternalPaymentRecord).where(
                            ExternalPaymentRecord.work_day_id == unit_id
                            if record.work_day_id is not None
                            else ExternalPaymentRecord.session_id == unit_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            settled_all = (
                all(int(r.balance_paise) == 0 for r in siblings)
                if siblings
                else record.balance_paise == 0
            )
            unit.payment_state = "SETTLED" if settled_all else "PARTIALLY_PAID"
            if settled_all and unit.payment_settled_at is None:
                # Prompt 17: authoritative settlement anchor for the
                # post-settlement complaint window (worker-confirmed receipt).
                unit.payment_settled_at = now
        else:
            unit.payment_state = "CONTESTED"
        unit.updated_at = now
        if decision == "confirm" and settled_all:
            if isinstance(unit, WorkDay):
                from app.modules.work.lifecycle import on_external_settled

                await on_external_settled(session, assignment, unit, now=now, settings=settings)
            else:
                # Prompt 16: RECORD_ONLY hourly obligations settle through the
                # same counterparty-confirmed receipt path as daily units.
                from app.modules.work.hourly_lifecycle import on_hourly_external_settled

                await on_hourly_external_settled(
                    session, assignment, unit, now=now, settings=settings
                )
    await scheduler.cancel(
        session,
        action_type="EXTERNAL_DECLARATION_EXPIRE",
        entity_id=declaration.id,
        reason="declaration_resolved_before_expiry",
        now=now,
    )
    _audit(
        session,
        actor_id=actor_id,
        action="payment.external_declaration_responded",
        entity_type="external_payment_declaration",
        entity_id=declaration.id,
        before={"status": before},
        after={"status": declaration.status},
    )
    _outbox(
        session,
        event_key=(
            f"external-declaration:{declaration.id}:{declaration.status}:{declaration.declared_by}"
        ),
        event_type="external_payment.confirmed"
        if decision == "confirm"
        else "external_payment.contested",
        aggregate_id=declaration.id,
        user_id=declaration.declared_by,
        update_kind=(
            "partially_confirmed"
            if decision == "confirm" and record.balance_paise > 0
            else ("fully_confirmed" if decision == "confirm" else "contested")
        ),
    )
    return declaration_view(declaration)
