"""Prompt 16 §6: RECORD_ONLY hourly work end to end through supported services.

RECORD_ONLY never creates an escrow order, tranche, capture or payment
operation and never calls a provider. Approval establishes an external
obligation; only a counterparty-confirmed declaration settles it, so silence
can never fabricate a payment or a completion reward.

The full capability set cannot hold on one unit: a contested declaration hands
the money to the dispute path and cannot then settle by itself, so the
incompatible outcomes are split across the scenarios below.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentDeclaration,
    ExternalPaymentRecord,
    FundingOrder,
    PaymentCapture,
    PaymentOperation,
)
from app.db.models.trust_ops import HonourEvent, OutboxEvent, ScheduledAction
from app.db.models.work import HourlySession
from app.modules.payments import service as pay_service
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.work import handlers as work_handlers
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_work_daily import (
    _ctx,
    _job,
    _outbox,
    _run_handler,
)
from tests.integration.test_work_hourly_execution import (
    START,
    _rows,
    _seed_hourly,
    _settings,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolate(truncate_tables: None) -> None:
    """Every scenario starts from an empty schema (no cross-scenario leakage)."""
    return None


async def _session(sessionmaker: Any, session_id: uuid.UUID) -> HourlySession:
    row: HourlySession
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
    return row


async def _record(sessionmaker: Any, session_id: uuid.UUID) -> ExternalPaymentRecord:
    row: ExternalPaymentRecord
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(
            select(ExternalPaymentRecord).where(ExternalPaymentRecord.session_id == session_id)
        )
    assert row is not None
    return row


async def _worked_record_only(
    sessionmaker: Any, *, minutes: int = 90
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Book → on-the-way → clock-in → employer confirm → clock-out → approve."""
    employer, worker, job_id, session_id = await _seed_hourly(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.on_the_way(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=START - dt.timedelta(minutes=20),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=worker, now=START
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=5),
        )
    out_at = START + dt.timedelta(minutes=minutes)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=out_at,
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=5),
            settings=_settings(),
        )
    return employer, worker, job_id, session_id


async def _declare(
    sessionmaker: Any,
    *,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    amount: int,
    now: dt.datetime,
) -> uuid.UUID:
    async with UnitOfWork(sessionmaker) as uow:
        view = await pay_service.declare_external_payment(
            uow.session,
            actor_id=actor_id,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=amount, method="CASH", masked_reference="**cash"
            ),
            now=now,
        )
    return uuid.UUID(str(view["id"]))


async def _respond(
    sessionmaker: Any,
    *,
    actor_id: uuid.UUID,
    declaration_id: uuid.UUID,
    decision: str,
    now: dt.datetime,
) -> dict[str, Any]:
    result: dict[str, Any]
    async with UnitOfWork(sessionmaker) as uow:
        result = await pay_service.respond_external_payment(
            uow.session,
            actor_id=actor_id,
            declaration_id=declaration_id,
            decision=decision,
            now=now,
            settings=_settings(),
        )
    return result


async def _declaration(sessionmaker: Any, declaration_id: uuid.UUID) -> ExternalPaymentDeclaration:
    row: ExternalPaymentDeclaration
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(ExternalPaymentDeclaration, declaration_id)
    return row


async def _assert_no_escrow_money_movement(sessionmaker: Any, session_id: uuid.UUID) -> None:
    """No order, tranche, capture, operation or provider row for this session."""
    async with UnitOfWork(sessionmaker) as uow:
        assignment_id = await uow.session.scalar(
            select(HourlySession.assignment_id).where(HourlySession.id == session_id)
        )
    assert assignment_id is not None
    assert (
        await _rows(
            sessionmaker,
            select(EscrowTranche).where(EscrowTranche.session_id == session_id),
        )
        == []
    )
    assert (
        await _rows(
            sessionmaker,
            select(FundingOrder).where(FundingOrder.assignment_id == assignment_id),
        )
        == []
    )
    assert (
        await _rows(
            sessionmaker,
            select(PaymentCapture).where(PaymentCapture.assignment_id == assignment_id),
        )
        == []
    )
    assert (
        await _rows(
            sessionmaker,
            select(PaymentOperation).where(PaymentOperation.assignment_id == assignment_id),
        )
        == []
    )
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, assignment_id)
    # RECORD_ONLY carries no provider: nothing could have been called.
    assert assignment.payment_mode == "RECORD_ONLY" and assignment.provider is None


async def test_record_only_hourly_receipt_settles_once_and_completes_the_job(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _worked_record_only(sessionmaker)
    hourly = await _session(sessionmaker, session_id)
    assert hourly.status == "APPROVED" and hourly.payment_state == "DUE"
    assert hourly.final_amount_paise == 15_000

    record = await _record(sessionmaker, session_id)
    assert record.state == "OUTSTANDING"
    assert record.agreed_due_paise == 15_000 and record.balance_paise == 15_000
    timers = {
        row.action_type
        for row in await _rows(
            sessionmaker,
            select(ScheduledAction).where(ScheduledAction.entity_id == record.id),
        )
    }
    assert timers == {"EXTERNAL_PAYMENT_REMINDER", "EXTERNAL_PAYMENT_ESCALATE"}
    dues = [
        row
        for row in await _outbox(sessionmaker, "external_payment.due")
        if str(row.aggregate_id) == str(record.id)
    ]
    assert {row.payload["user_id"] for row in dues} == {str(worker), str(employer)}
    await _assert_no_escrow_money_movement(sessionmaker, session_id)

    # 1) Partial external payment declared by the employer, confirmed by the worker.
    first = await _declare(
        sessionmaker,
        actor_id=employer,
        session_id=session_id,
        amount=6_000,
        now=START + dt.timedelta(hours=2),
    )
    await _respond(
        sessionmaker,
        actor_id=worker,
        declaration_id=first,
        decision="confirm",
        now=START + dt.timedelta(hours=3),
    )
    record = await _record(sessionmaker, session_id)
    hourly = await _session(sessionmaker, session_id)
    assert record.state == "PARTIALLY_PAID"
    assert record.confirmed_total_paise == 6_000 and record.balance_paise == 9_000
    assert hourly.status == "APPROVED" and hourly.payment_state == "PARTIALLY_PAID"
    # The job is not completed while money is outstanding.
    assert (await _job(sessionmaker, job_id)).status in {"BOOKED", "IN_PROGRESS"}

    # 2) The worker independently reports the remaining balance; the employer acks.
    second = await _declare(
        sessionmaker,
        actor_id=worker,
        session_id=session_id,
        amount=9_000,
        now=START + dt.timedelta(hours=4),
    )
    await _respond(
        sessionmaker,
        actor_id=employer,
        declaration_id=second,
        decision="confirm",
        now=START + dt.timedelta(hours=5),
    )
    record = await _record(sessionmaker, session_id)
    hourly = await _session(sessionmaker, session_id)
    assert record.state == "SETTLED" and record.balance_paise == 0
    assert record.confirmed_total_paise == record.agreed_due_paise == 15_000
    assert hourly.status == "PAID" and hourly.payment_state == "SETTLED"
    assert (await _job(sessionmaker, job_id)).status == "COMPLETED"

    async with UnitOfWork(sessionmaker) as uow:
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(HonourEvent.event_type == "completed_work")
                )
            )
            .scalars()
            .all()
        )
    assert len(events) == 2 and {row.user_id for row in events} == {worker, employer}

    # 3) Replaying the settled confirmation changes nothing (no second payout,
    #    no second reward, no counter drift).
    with pytest.raises(Conflict):
        await _respond(
            sessionmaker,
            actor_id=employer,
            declaration_id=second,
            decision="confirm",
            now=START + dt.timedelta(hours=6),
        )
    record = await _record(sessionmaker, session_id)
    assert record.confirmed_total_paise == 15_000 and record.balance_paise == 0
    async with UnitOfWork(sessionmaker) as uow:
        again = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(HonourEvent.event_type == "completed_work")
                )
            )
            .scalars()
            .all()
        )
    assert len(again) == 2
    await _assert_no_escrow_money_movement(sessionmaker, session_id)


async def test_record_only_hourly_reminder_escalation_then_settlement(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _worked_record_only(sessionmaker)
    record = await _record(sessionmaker, session_id)
    approved_at = cast(dt.datetime, (await _session(sessionmaker, session_id)).approved_at)

    # 24h reminder: nothing before the deadline, both parties notified after it.
    await _run_handler(
        sessionmaker,
        _Clock(START + dt.timedelta(hours=1)),
        work_handlers.external_payment_reminder,
        "EXTERNAL_PAYMENT_REMINDER",
        record.id,
    )
    frozen = _Clock(approved_at + dt.timedelta(hours=23, minutes=59))
    before = await _run_handler(
        sessionmaker,
        frozen,
        work_handlers.external_payment_reminder,
        "EXTERNAL_PAYMENT_REMINDER",
        record.id,
    )
    assert before.noop
    reminded = await _run_handler(
        sessionmaker,
        _Clock(approved_at + dt.timedelta(hours=24)),
        work_handlers.external_payment_reminder,
        "EXTERNAL_PAYMENT_REMINDER",
        record.id,
    )
    assert reminded.result == {"reminded": True}
    assert (await _record(sessionmaker, session_id)).state == "OUTSTANDING"

    # 72h escalation alerts support but settles nothing.
    early = await _run_handler(
        sessionmaker,
        _Clock(approved_at + dt.timedelta(hours=71, minutes=59)),
        work_handlers.external_payment_escalate,
        "EXTERNAL_PAYMENT_ESCALATE",
        record.id,
    )
    assert early.noop
    escalated = await _run_handler(
        sessionmaker,
        _Clock(approved_at + dt.timedelta(hours=72)),
        work_handlers.external_payment_escalate,
        "EXTERNAL_PAYMENT_ESCALATE",
        record.id,
    )
    assert escalated.result == {"escalated": True}
    hourly = await _session(sessionmaker, session_id)
    assert hourly.status == "APPROVED" and hourly.payment_state == "DUE"

    # Final settlement still requires the counterparty-confirmed receipt.
    declaration = await _declare(
        sessionmaker,
        actor_id=employer,
        session_id=session_id,
        amount=15_000,
        now=approved_at + dt.timedelta(hours=73),
    )
    await _respond(
        sessionmaker,
        actor_id=worker,
        declaration_id=declaration,
        decision="confirm",
        now=approved_at + dt.timedelta(hours=74),
    )
    hourly = await _session(sessionmaker, session_id)
    assert hourly.status == "PAID" and hourly.payment_state == "SETTLED"
    assert (await _job(sessionmaker, job_id)).status == "COMPLETED"
    assert (await _record(sessionmaker, session_id)).balance_paise == 0
    await _assert_no_escrow_money_movement(sessionmaker, session_id)


async def test_record_only_hourly_contested_declaration_expires_without_settling(
    sessionmaker: Any,
) -> None:
    employer, worker, job_id, session_id = await _worked_record_only(sessionmaker)
    record = await _record(sessionmaker, session_id)
    declared_at = START + dt.timedelta(hours=2)
    declaration_id = await _declare(
        sessionmaker, actor_id=employer, session_id=session_id, amount=15_000, now=declared_at
    )
    contested = await _respond(
        sessionmaker,
        actor_id=worker,
        declaration_id=declaration_id,
        decision="contest",
        now=declared_at + dt.timedelta(hours=1),
    )
    assert contested["status"] == "CONTESTED"
    record = await _record(sessionmaker, session_id)
    hourly = await _session(sessionmaker, session_id)
    assert record.state == "CONTESTED" and record.confirmed_total_paise == 0
    assert hourly.payment_state == "CONTESTED"
    # The job stays open and no completion reward is invented.
    assert (await _job(sessionmaker, job_id)).status in {"BOOKED", "IN_PROGRESS"}
    async with UnitOfWork(sessionmaker) as uow:
        assert (
            await uow.session.scalar(
                select(HonourEvent.id).where(HonourEvent.event_type == "completed_work")
            )
            is None
        )

    # A contested record refuses further declarations and the reminder/escalation
    # handlers refuse to nudge a contested obligation.
    async with UnitOfWork(sessionmaker) as uow:
        with pytest.raises(Conflict) as refused:
            await pay_service.declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=session_id,
                unit_type="session",
                body=ExternalDeclarationCreate(
                    amount_paise=15_000, method="CASH", masked_reference="**cash"
                ),
                now=declared_at + dt.timedelta(hours=2),
            )
    assert refused.value.details["reason"] == "external_payment_record_contested"
    for handler, action_type in (
        (work_handlers.external_payment_reminder, "EXTERNAL_PAYMENT_REMINDER"),
        (work_handlers.external_payment_escalate, "EXTERNAL_PAYMENT_ESCALATE"),
    ):
        result = await _run_handler(
            sessionmaker,
            _Clock(declared_at + dt.timedelta(hours=80)),
            handler,
            action_type,
            record.id,
        )
        assert result.noop

    # A contest resolves the declaration, so its expiry timer is cancelled: the
    # contested record is handed to the dispute path, never auto-expired open.
    expire_action: Any
    async with UnitOfWork(sessionmaker) as uow:
        expire_action = await uow.session.scalar(
            select(ScheduledAction).where(
                ScheduledAction.action_type == "EXTERNAL_DECLARATION_EXPIRE",
                ScheduledAction.entity_id == declaration_id,
            )
        )
    assert expire_action is not None and expire_action.status == "cancelled"
    assert (await _declaration(sessionmaker, declaration_id)).status == "CONTESTED"
    await _assert_no_escrow_money_movement(sessionmaker, session_id)


async def test_record_only_hourly_unanswered_declaration_expires_then_settles(
    sessionmaker: Any,
) -> None:
    """An unanswered declaration expires; the wage survives and still settles."""
    employer, worker, job_id, session_id = await _worked_record_only(sessionmaker)
    record = await _record(sessionmaker, session_id)
    declared_at = START + dt.timedelta(hours=2)
    declaration_id = await _declare(
        sessionmaker, actor_id=employer, session_id=session_id, amount=6_000, now=declared_at
    )

    from app.modules.scheduler.handlers import external_declaration_expire

    expired_at = declared_at + dt.timedelta(hours=24)
    async with UnitOfWork(sessionmaker) as uow:
        ctx = _ctx(uow.session, _Clock(expired_at), "EXTERNAL_DECLARATION_EXPIRE", declaration_id)
        ctx.claim.payload = {
            "declaration_id": str(declaration_id),
            "expires_at": expired_at.isoformat(),
        }
        result = await external_declaration_expire(ctx)
    assert result.result == {"status": "EXPIRED"}
    declaration = await _declaration(sessionmaker, declaration_id)
    assert declaration.status == "EXPIRED"
    record = await _record(sessionmaker, session_id)
    # Silence neither confirms nor forfeits: the obligation is still outstanding.
    assert record.state == "OUTSTANDING" and record.balance_paise == 15_000
    hourly = await _session(sessionmaker, session_id)
    assert hourly.status == "APPROVED" and hourly.payment_state == "DUE"
    async with UnitOfWork(sessionmaker) as uow:
        expired_notifications = (
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "external_payment.expired")
                )
            )
            .scalars()
            .all()
        )
    assert {row.payload["user_id"] for row in expired_notifications} == {
        str(worker),
        str(employer),
    }

    # A fresh declaration after expiry settles the full obligation exactly once.
    again = await _declare(
        sessionmaker,
        actor_id=worker,
        session_id=session_id,
        amount=15_000,
        now=expired_at + dt.timedelta(hours=1),
    )
    await _respond(
        sessionmaker,
        actor_id=employer,
        declaration_id=again,
        decision="confirm",
        now=expired_at + dt.timedelta(hours=2),
    )
    record = await _record(sessionmaker, session_id)
    assert record.state == "SETTLED" and record.balance_paise == 0
    hourly = await _session(sessionmaker, session_id)
    assert hourly.status == "PAID"
    assert (await _job(sessionmaker, job_id)).status == "COMPLETED"
    await _assert_no_escrow_money_movement(sessionmaker, session_id)


class _Clock:
    """Minimal frozen clock for handler invocations."""

    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now
