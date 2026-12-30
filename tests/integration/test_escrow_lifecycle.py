"""Prompt 14 ESCROW lifecycle evidence on real PostgreSQL and the mock provider."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.core.config import PaymentMode
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.disputes import Dispute
from app.db.models.identity import AdminActionApproval, AdminUser
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.payments import (
    EscrowTranche,
    FundingOrder,
    LedgerEntry,
    LedgerGroup,
    PaymentAccount,
    PaymentCapture,
    PaymentEvent,
    PaymentOperation,
    PaymentProviderAttempt,
    ProviderCall,
    ReconciliationItem,
)
from app.db.models.trust_ops import (
    AuditLog,
    HonourEvent,
    Notification,
    OutboxEvent,
    ScheduledAction,
)
from app.db.models.work import ArrivalCheck, HourlySession, HourlySessionEvent, WorkDay
from app.modules.jobs.schemas import JobCreate
from app.modules.jobs.service import JobService
from app.modules.jobs.service import Principal as JobPrincipal
from app.modules.payments import admin, dispatcher, funding, handlers, settlement, tranches
from app.modules.payments.policy import financial_terms, hourly_amount, split
from app.modules.payments.providers.factory import provider_for
from app.modules.payments.providers.protocol import ProviderEvidence, ProviderOutcome
from app.modules.payments.reconciliation import reconcile
from app.modules.payments.service import receive_webhook, webhook_signature
from app.modules.reference.seed import run_seed
from app.modules.requests.service import Principal, RequestService
from app.modules.scheduler.contracts import HandlerResult
from app.workers.outbox_publisher import OutboxPublisher
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.integration.jobs_support import app_settings, client_for, create_app, headers, job_body
from tests.integration.requests_support import make_employer, make_worker, reference_data
from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration
NOW = dt.datetime(2026, 12, 19, 6, tzinfo=dt.UTC)


class SettingsStub:
    def __init__(self, **overrides: Any) -> None:
        self.overrides = overrides

    async def get(self, key: str) -> Any:
        from app.modules.reference.settings_registry import BY_KEY

        return self.overrides.get(key, BY_KEY[key].default)


class Redis:
    async def publish(self, *_args: Any, **_kwargs: Any) -> int:
        return 1


async def booking(
    sessions: Any,
    clock: Any,
    *,
    days: int = 1,
    plan: str = "full_upfront",
    hourly: bool = False,
    wage: int = 60000,
) -> dict[str, Any]:
    clock.set(NOW)
    await run_seed(sessions)
    refs = await reference_data(sessions)
    employer, employer_session = await make_employer(sessions, now=NOW, refs=refs)
    worker, worker_session = await make_worker(sessions, now=NOW, refs=refs)
    jobs = JobService(sessions, clock, SettingsStub())
    start = dt.date(2026, 12, 20)
    values = job_body(
        refs,
        start_date=start,
        end_date=start + dt.timedelta(days=days - 1),
        job_type="per_hour" if hourly else "per_day",
        funding_plan=plan,
    )
    if not hourly:
        values["wage_per_day_paise"] = wage
    async with UnitOfWork(sessions) as uow:
        created = await jobs.create(
            uow.session,
            principal=JobPrincipal(employer, employer_session),
            body=JobCreate.model_validate(values),
        )
        job = uuid.UUID(created["job"]["id"])
    requests = RequestService(
        sessions, clock, SettingsStub(), deployment_payment_mode="ESCROW", mock_allowed=True
    )
    async with UnitOfWork(sessions) as uow:
        offered = await requests.create_request(
            uow.session,
            principal=Principal(employer, employer_session),
            job_id=job,
            worker_user_id=worker,
        )
        request = uuid.UUID(offered["request"]["id"])
    async with UnitOfWork(sessions) as uow:
        await requests.accept(
            uow.session, principal=Principal(worker, worker_session), request_id=request
        )
        uow.session.raw.add(
            PaymentAccount(
                user_id=worker,
                provider="mock",
                provider_account_id=f"account:{worker}",
                payout_type="upi",
                masked_identifier="****23",
                kyc_status="verified",
                verified_at=NOW,
            )
        )
    async with UnitOfWork(sessions) as uow:
        assignment = (
            await uow.session.execute(
                select(BookingAssignment).where(BookingAssignment.job_id == job)
            )
        ).scalar_one()
        rows = (
            (
                await uow.session.execute(
                    select(WorkDay)
                    .where(WorkDay.assignment_id == assignment.id)
                    .order_by(WorkDay.work_date)
                )
            )
            .scalars()
            .all()
        )
    return {
        "job": job,
        "assignment": assignment.id,
        "request": request,
        "employer": employer,
        "worker": worker,
        "employer_session": employer_session,
        "worker_session": worker_session,
        "days": [row.id for row in rows],
    }


def settings_for(base: Any, tmp_path: Any) -> Any:
    return base.model_copy(
        update={
            "payment_mode": PaymentMode.ESCROW,
            "payment_webhook_secret": SecretStr("escrow-test-webhook-secret"),
            "mock_payment_state_path": str(tmp_path / "mock.json"),
        }
    )


async def checkout(sessions: Any, clock: Any, ids: dict[str, Any]) -> dict[str, Any]:
    async with UnitOfWork(sessions) as uow:
        result = await funding.create_orders(
            uow.session, job_id=ids["job"], actor_id=ids["employer"], now=clock.now()
        )
    return result


async def publish(sessions: Any, settings: Any, clock: Any) -> dict[str, int]:
    result = await OutboxPublisher(sessions, settings, clock, cast(Any, Redis())).run_once(
        batch_size=100
    )
    assert result["failed"] == 0, result
    return result


async def event(
    sessions: Any,
    settings: Any,
    clock: Any,
    *,
    kind: str,
    event_id: str | None = None,
    **payload: Any,
) -> dict[str, Any]:
    body = json.dumps(
        {
            "event_id": event_id or str(uuid.uuid4()),
            "event_type": kind,
            "occurred_at": clock.now().isoformat(),
            **payload,
        },
        separators=(",", ":"),
    ).encode()
    timestamp = str(int(clock.now().timestamp()))
    assert settings.payment_webhook_secret is not None
    signature = webhook_signature(
        settings.payment_webhook_secret.get_secret_value(),
        timestamp=timestamp,
        environment=settings.app_env.value,
        body=body,
    )
    return await receive_webhook(
        sessions,
        settings=settings,
        clock=clock,
        timestamp=timestamp,
        signature=signature,
        body=body,
    )


async def capture(
    sessions: Any,
    settings: Any,
    clock: Any,
    ids: dict[str, Any],
    tranche: uuid.UUID,
    amount: int,
    *,
    event_id: str | None = None,
    occurred: dt.datetime | None = None,
    gateway_fee: int | None = None,
) -> None:
    async with UnitOfWork(sessions) as uow:
        order = (
            await uow.session.execute(
                select(FundingOrder)
                .where(FundingOrder.tranche_id == tranche)
                .order_by(FundingOrder.attempt_no.desc())
                .limit(1)
            )
        ).scalar_one()
        assert order.provider_order_id is not None
        reference = order.provider_order_id
    await event(
        sessions,
        settings,
        clock,
        kind="payment.captured",
        event_id=event_id,
        order_id=reference,
        payment_id=f"pay:{reference}",
        provider_account_id=f"account:{ids['worker']}",
        amount_paise=amount,
        currency="INR",
        **({"occurred_at": occurred.isoformat()} if occurred else {}),
        **({"gateway_fee_paise": gateway_fee} if gateway_fee is not None else {}),
    )
    await publish(sessions, settings, clock)


async def ready(sessions: Any, settings: Any, clock: Any, ids: dict[str, Any]) -> dict[str, Any]:
    result = await checkout(sessions, clock, ids)
    await publish(sessions, settings, clock)
    return result


async def test_m3_full_upfront_requires_every_tranche_and_duplicate_capture_is_once(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, days=2)
    initial = await checkout(sessionmaker, frozen_clock, ids)
    assert initial["status"] == "pending" and len(initial["orders"]) == 2
    assert all(row["checkout"] is None for row in initial["orders"])
    await publish(sessionmaker, settings, frozen_clock)
    second = await checkout(sessionmaker, frozen_clock, ids)
    assert second["status"] == "ready"
    assert {row["order_id"] for row in second["orders"]} == {
        row["order_id"] for row in initial["orders"]
    }
    assert all(
        row["checkout"]["url"].startswith("/dev/mock-provider/pay/") for row in second["orders"]
    )
    one, two = (uuid.UUID(row["tranche_id"]) for row in second["orders"])
    await capture(sessionmaker, settings, frozen_clock, ids, one, 60000, event_id="one")
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        job = await uow.session.raw.get_one(Job, ids["job"])
        assert (
            assignment.status == "accepted_awaiting_funding"
            and job.status == "ACCEPTED_AWAITING_FUNDING"
        )
    await capture(sessionmaker, settings, frozen_clock, ids, two, 60000, event_id="two")
    await capture(sessionmaker, settings, frozen_clock, ids, two, 60000, event_id="two")
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        job = await uow.session.raw.get_one(Job, ids["job"])
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.assignment_id == ids["assignment"])
                )
            )
            .scalars()
            .all()
        )
        assert assignment.status == "booked" and job.status == "BOOKED"
        assert len(groups) == 2 and all(group.phase == "P1" for group in groups)
        actions = (
            (
                await uow.session.execute(
                    select(ScheduledAction).where(
                        ScheduledAction.entity_id == ids["assignment"],
                        ScheduledAction.action_type.in_(
                            ("FUNDING_WINDOW_EXPIRE", "FUNDING_REMINDER")
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert all(row.status == "cancelled" for row in actions)
        view = await funding.tranche_view(uow.session, one, ids["worker"])
        assert view["status"] == "FUNDED" and view["order"]["checkout"]["order_id"]


async def test_rolling_first_shift_only_and_future_timers(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, days=10, plan="per_day_tranche")
    initial = await checkout(sessionmaker, frozen_clock, ids)
    assert len(initial["orders"]) == 1
    await publish(sessionmaker, settings, frozen_clock)
    await capture(
        sessionmaker,
        settings,
        frozen_clock,
        ids,
        uuid.UUID(initial["orders"][0]["tranche_id"]),
        60000,
    )
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        assert assignment.status == "booked"
        rows = (
            (
                await uow.session.execute(
                    select(EscrowTranche).where(EscrowTranche.assignment_id == assignment.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 10 and sum(row.status == "FUNDED" for row in rows) == 1
        timers = (
            (
                await uow.session.execute(
                    select(ScheduledAction).where(
                        ScheduledAction.action_type.in_(
                            (
                                "NEXT_DAY_FUNDING_REMINDER_18",
                                "NEXT_DAY_FUNDING_REMINDER_1930",
                                "NEXT_DAY_FUNDING_EXPIRE",
                                "UNFUNDED_JOB_CANCEL",
                            )
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(timers) == 36
        assert all(row.entity_type == "escrow_tranche" for row in timers)


async def test_split_release_refund_and_ledger_rounding(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1001)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1001)
    worker, employer = split(1001, 70)
    assert (worker, employer) == (701, 300)
    assert hourly_amount(101, 30) == 51
    async with UnitOfWork(sessionmaker) as uow:
        operations = await settlement.release_tranche(
            uow.session,
            tranche_id=tranche,
            worker_amount=worker,
            reason="split",
            actor=ids["employer"],
            now=frozen_clock.now(),
        )
        assert sorted(row.requested_amount_paise for row in operations) == [300, 701]
    async with UnitOfWork(sessionmaker) as uow:
        replay = await settlement.release_tranche(
            uow.session,
            tranche_id=tranche,
            worker_amount=worker,
            reason="split",
            actor=ids["employer"],
            now=frozen_clock.now(),
        )
        assert len(replay) == 2
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert all(row.status == "SUBMITTED" for row in operations)
        assert all(row.provider_reference for row in operations)
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state == "PENDING"
    for index, operation in enumerate(operations):
        kind = "release.settled" if operation.kind == "RELEASE" else "refund.processed"
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind=kind,
            operation_key=operation.operation_key,
            provider_reference=operation.provider_reference,
            amount_paise=operation.requested_amount_paise,
        )
        await publish(sessionmaker, settings, frozen_clock)
        if index == 0:
            async with UnitOfWork(sessionmaker) as uow:
                day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
                assert day.payment_state != "SETTLED"
    async with UnitOfWork(sessionmaker) as uow:
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state == "SETTLED"
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.status == "PARTIALLY_RELEASED" and (
            row.released_to_worker_paise,
            row.refunded_to_employer_paise,
        ) == (701, 300)
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(group.phase for group in groups) == ["P1", "P2", "P3", "P4"]
        for group in groups:
            entries = (
                (
                    await uow.session.execute(
                        select(LedgerEntry).where(LedgerEntry.entry_group_id == group.id)
                    )
                )
                .scalars()
                .all()
            )
            assert sum(
                entry.amount_paise for entry in entries if entry.direction == "debit"
            ) == sum(entry.amount_paise for entry in entries if entry.direction == "credit")
    await _p5_provider_reported_fee_is_append_only_and_separate_from_wage(
        sessionmaker, frozen_clock, test_settings, tmp_path
    )


async def test_late_capture_is_independently_refunded(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    frozen_clock.advance(seconds=1801)
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 60000)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        capture_row = (
            await uow.session.execute(
                select(PaymentCapture).where(PaymentCapture.tranche_id == tranche)
            )
        ).scalar_one()
        operation = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
            )
        ).scalar_one()
        assert capture_row.disposition == "LATE_REFUND_REQUIRED" and operation.kind == "REFUND"
        assert operation.status == "REQUESTED"
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
        assert operation.status == "SUBMITTED" and operation.provider_reference
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="refund.processed",
        operation_key=operation.operation_key,
        provider_reference=operation.provider_reference,
        amount_paise=60000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.status == "PENDING_FUNDING" and row.refunded_to_employer_paise == 0
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(group.phase for group in groups) == ["P1", "P4"]


@pytest.mark.parametrize(
    ("seconds_before", "arrived", "worker_cancel", "expected"),
    [
        pytest.param(20 * 3600, False, False, 0, id="20-False-False-0"),
        pytest.param(12 * 3600 + 1, False, False, 0, id="12h-plus-1s"),
        pytest.param(12 * 3600, False, False, 250, id="12-False-False-250"),
        pytest.param(12 * 3600 - 1, False, False, 250, id="12h-minus-1s"),
        pytest.param(5 * 3600, False, False, 250, id="5-False-False-250"),
        pytest.param(0, True, False, 500, id="0-True-False-500"),
        pytest.param(5 * 3600, False, True, 0, id="5-False-True-0"),
    ],
)
async def test_e9_cancellation_policy(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    seconds_before: int,
    arrived: bool,
    worker_cancel: bool,
    expected: int,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    shift = dt.datetime(2026, 12, 20, 3, 30, tzinfo=dt.UTC)
    frozen_clock.set(shift - dt.timedelta(seconds=seconds_before))
    assert (shift - frozen_clock.now()).total_seconds() == seconds_before
    from app.modules.payments.cancellation import _arrived, cancel_with_settlement

    if arrived:
        async with UnitOfWork(sessionmaker) as uow:
            day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
            day.worker_arrived_at = shift - dt.timedelta(minutes=1)
            day.status = "WORKER_ARRIVED"
            assert not await _arrived(uow.session, day, frozen_clock.now())
            day.arrival_confirmed_at = shift
            day.arrival_confirmed_by = "system"
            assert not await _arrived(uow.session, day, frozen_clock.now())
            location = ArrivalCheck(
                assignment_id=ids["assignment"],
                work_day_id=day.id,
                distance_m=20,
                within_radius=True,
                captured_at=shift - dt.timedelta(minutes=1),
            )
            uow.session.raw.add(location)
            await uow.session.flush()
            assert await _arrived(uow.session, day, frozen_clock.now())
            location.within_radius = False
            await uow.session.flush()
            assert not await _arrived(uow.session, day, frozen_clock.now())
            day.arrival_confirmed_by = "employer"
            day.arrival_confirmed_at = shift + dt.timedelta(minutes=1)
            assert not await _arrived(uow.session, day, frozen_clock.now())
            day.arrival_confirmed_at = shift
            day.status = "ARRIVAL_CONFIRMED"
            assert await _arrived(uow.session, day, frozen_clock.now())

    async with UnitOfWork(sessionmaker) as uow:
        await cancel_with_settlement(
            uow.session,
            job_id=ids["job"],
            actor=ids["worker"] if worker_cancel else ids["employer"],
            worker_cancel=worker_cancel,
            reason="other",
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert sum(row.requested_amount_paise for row in rows if row.kind == "RELEASE") == expected
        assert (
            sum(row.requested_amount_paise for row in rows if row.kind == "REFUND")
            == 1000 - expected
        )
        assert sum(row.requested_amount_paise for row in rows) == 1000
        assert all(row.status == "REQUESTED" and row.confirmed_amount_paise is None for row in rows)
        assert await settlement.capacity(uow.session, tranche) == (1000, 1000)
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(HonourEvent.assignment_id == ids["assignment"])
                )
            )
            .scalars()
            .all()
        )
        late = [event for event in events if event.event_type == "employer_late_cancel"]
        assert len(late) == int(not worker_cancel and seconds_before < 12 * 3600)
        assert all(event.effective_delta == -3 for event in late)
        worker_events = [event for event in events if event.event_type == "worker_cancel"]
        assert len(worker_events) == int(worker_cancel)
        assert all(event.effective_delta == -6 for event in worker_events)
    await _confirm_cancellation_operations(
        sessionmaker, settings, frozen_clock, ids["assignment"], 1000
    )
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert (row.released_to_worker_paise, row.refunded_to_employer_paise) == (
            expected,
            1000 - expected,
        )
        assert await settlement.capacity(uow.session, tranche) == (1000, 1000)


async def _confirm_cancellation_operations(
    sessions: Any, settings: Any, clock: Any, assignment: uuid.UUID, principal: int
) -> list[PaymentOperation]:
    await publish(sessions, settings, clock)
    async with UnitOfWork(sessions) as uow:
        operations: list[PaymentOperation] = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.assignment_id == assignment)
                )
            )
            .scalars()
            .all()
        )
        assert operations and all(
            row.status == "SUBMITTED" and row.provider_reference for row in operations
        )
        pending = [
            (row.kind, row.operation_key, row.provider_reference, row.requested_amount_paise)
            for row in operations
        ]
    for kind, key, reference, amount in pending:
        await event(
            sessions,
            settings,
            clock,
            kind="release.settled" if kind == "RELEASE" else "refund.processed",
            operation_key=key,
            provider_reference=reference,
            amount_paise=amount,
        )
        await publish(sessions, settings, clock)
    async with UnitOfWork(sessions) as uow:
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.assignment_id == assignment)
                )
            )
            .scalars()
            .all()
        )
        assert all(
            row.status == "CONFIRMED" and row.confirmed_amount_paise == row.requested_amount_paise
            for row in operations
        )
        captures = (
            (
                await uow.session.execute(
                    select(PaymentCapture).where(
                        PaymentCapture.assignment_id == assignment,
                        PaymentCapture.disposition == "APPLIED",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert sum(row.actual_paise for row in captures) == principal
        assert sum(row.confirmed_amount_paise or 0 for row in operations) == principal
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.assignment_id == assignment)
                )
            )
            .scalars()
            .all()
        )
        assert groups
        for group in groups:
            entries = (
                (
                    await uow.session.execute(
                        select(LedgerEntry).where(LedgerEntry.entry_group_id == group.id)
                    )
                )
                .scalars()
                .all()
            )
            assert sum(row.amount_paise for row in entries if row.direction == "debit") == sum(
                row.amount_paise for row in entries if row.direction == "credit"
            )
    return operations


async def test_cancellation_preserves_completed_prior_day_wage(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000, days=2)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranches = [uuid.UUID(order["tranche_id"]) for order in initial["orders"]]
    for tranche in tranches:
        await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    async with UnitOfWork(sessionmaker) as uow:
        prior = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        prior.status = "WORK_FINISHED"
        prior.work_finished_at = prior.scheduled_end_at
        shift = (await uow.session.raw.get_one(WorkDay, ids["days"][1])).scheduled_start_at
    frozen_clock.set(shift - dt.timedelta(hours=12))
    from app.modules.payments.cancellation import cancel_with_settlement

    async with UnitOfWork(sessionmaker) as uow:
        await cancel_with_settlement(
            uow.session,
            job_id=ids["job"],
            actor=ids["employer"],
            worker_cancel=False,
            reason="other",
            now=frozen_clock.now(),
            settings=SettingsStub(),
        )
    operations = await _confirm_cancellation_operations(
        sessionmaker, settings, frozen_clock, ids["assignment"], 2000
    )
    by_tranche: dict[uuid.UUID, dict[str, int]] = {}
    for operation in operations:
        by_tranche.setdefault(operation.tranche_id, {})[operation.kind] = (
            operation.confirmed_amount_paise or 0
        )
    assert by_tranche == {tranches[0]: {"RELEASE": 1000}, tranches[1]: {"REFUND": 1000}}
    async with UnitOfWork(sessionmaker) as uow:
        assert (await uow.session.raw.get_one(WorkDay, ids["days"][0])).status == "WORK_FINISHED"
        assert (await uow.session.raw.get_one(WorkDay, ids["days"][1])).status == "CANCELLED"


async def admin_user(sessions: Any, role: str = "super_admin") -> uuid.UUID:
    actor = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            AdminUser(
                id=actor,
                email=f"{actor}@example.test",
                full_name="Financial Admin",
                role=role,
                password_hash="not-used",
                totp_enabled=True,
            )
        )
    return actor


async def test_admin_maker_checker_threshold_cumulative_and_audit(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    maker, checker = await admin_user(sessionmaker), await admin_user(sessionmaker)
    gate = SettingsStub(MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE=500)
    async with UnitOfWork(sessionmaker) as uow:
        first = await admin.manual(
            uow.session,
            tranche_id=tranche,
            kind="release",
            amount=200,
            reason="first split",
            actor=maker,
            now=frozen_clock.now(),
            settings=gate,
        )
        assert first["requires_approval"] is False
    async with UnitOfWork(sessionmaker) as uow:
        second = await admin.manual(
            uow.session,
            tranche_id=tranche,
            kind="refund",
            amount=300,
            reason="second split",
            actor=maker,
            now=frozen_clock.now(),
            settings=gate,
        )
        assert second["requires_approval"] is True
    approval = uuid.UUID(second["approval_id"])
    with pytest.raises(Forbidden):
        async with UnitOfWork(sessionmaker) as uow:
            await admin.decision(
                uow.session,
                approval_id=approval,
                kind="refund",
                amount=300,
                reason="second split",
                actor=maker,
                action="approve",
                now=frozen_clock.now(),
            )
    async with UnitOfWork(sessionmaker) as uow:
        await admin.decision(
            uow.session,
            approval_id=approval,
            kind="refund",
            amount=300,
            reason="second split",
            actor=checker,
            action="approve",
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await admin.decision(
            uow.session,
            approval_id=approval,
            kind="refund",
            amount=300,
            reason="second split",
            actor=maker,
            action="execute",
            now=frozen_clock.now(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(AdminActionApproval, approval)
        assert (
            row.state == "executed"
            and row.checker_admin_id == checker
            and row.related_assignment_id == ids["assignment"]
        )
        audits = (
            (
                await uow.session.execute(
                    select(AuditLog).where(
                        AuditLog.action.in_(
                            (
                                "payment.manual_proposed",
                                "payment.manual_approve",
                                "payment.manual_execute",
                            )
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 3


async def test_topup_identity_and_base_funding_requirement(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await tranches.topup(
                uow.session,
                job_id=ids["job"],
                actor_id=ids["employer"],
                work_day_id=ids["days"][0],
                session_id=None,
                amount_paise=100,
                occurrence="bonus",
                now=frozen_clock.now(),
            )
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    await capture(
        sessionmaker,
        settings,
        frozen_clock,
        ids,
        uuid.UUID(initial["orders"][0]["tranche_id"]),
        60000,
    )
    async with UnitOfWork(sessionmaker) as uow:
        top = await tranches.topup(
            uow.session,
            job_id=ids["job"],
            actor_id=ids["employer"],
            work_day_id=ids["days"][0],
            session_id=None,
            amount_paise=100,
            occurrence="bonus",
            now=frozen_clock.now(),
        )
        assert top["status"] == "REQUESTED" and top["breakdown"]["total_paise"] == 100
    async with UnitOfWork(sessionmaker) as uow:
        again = await tranches.topup(
            uow.session,
            job_id=ids["job"],
            actor_id=ids["employer"],
            work_day_id=ids["days"][0],
            session_id=None,
            amount_paise=100,
            occurrence="bonus",
            now=frozen_clock.now(),
        )
        assert again["order_id"] == top["order_id"]
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await tranches.topup(
                uow.session,
                job_id=ids["job"],
                actor_id=ids["employer"],
                work_day_id=ids["days"][0],
                session_id=None,
                amount_paise=101,
                occurrence="bonus",
                now=frozen_clock.now(),
            )


async def test_dispute_freeze_then_authorized_split_replays(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    actor = await admin_user(sessionmaker)
    dispute = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            Dispute(
                id=dispute,
                kind="FINANCIAL",
                scope_type="work_day",
                assignment_id=ids["assignment"],
                work_day_id=ids["days"][0],
                raised_by=ids["worker"],
                raised_by_role="worker",
                against_user_id=ids["employer"],
                category="wrong_amount",
                description="test",
                status="OPEN",
            )
        )
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.freeze_tranche(
            uow.session,
            tranche_id=tranche,
            dispute_id=dispute,
            actor=ids["worker"],
            now=frozen_clock.now(),
        )
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await settlement.reserve(
                uow.session,
                tranche_id=tranche,
                kind="RELEASE",
                amount_paise=100,
                occurrence="blocked",
                actor_id=ids["employer"],
                now=frozen_clock.now(),
            )
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(Dispute, dispute)
        row.status = "RESOLVED"
        row.decision = "SPLIT"
        row.split_worker_pct = 70
        row.decided_by = actor
        row.decided_at = frozen_clock.now()
    async with UnitOfWork(sessionmaker) as uow:
        result = await settlement.settle_dispute(
            uow.session, tranche_id=tranche, dispute_id=dispute, actor=actor, now=frozen_clock.now()
        )
        assert sorted(row.requested_amount_paise for row in result) == [300, 700]
    async with UnitOfWork(sessionmaker) as uow:
        replay = await settlement.settle_dispute(
            uow.session, tranche_id=tranche, dispute_id=dispute, actor=actor, now=frozen_clock.now()
        )
        assert len(replay) == 2
        day = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        assert day.payment_state == "PENDING"
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
    for index, operation in enumerate(operations):
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind="release.settled" if operation.kind == "RELEASE" else "refund.processed",
            operation_key=operation.operation_key,
            provider_reference=operation.provider_reference,
            amount_paise=operation.requested_amount_paise,
        )
        await publish(sessionmaker, settings, frozen_clock)
        async with UnitOfWork(sessionmaker) as uow:
            row = await uow.session.raw.get_one(Dispute, dispute)
            assert row.settlement_status == ("PARTIALLY_SETTLED" if index == 0 else "SETTLED")


async def test_reconciliation_reports_missing_in_ledger_and_alerts_super_admin(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    frozen_clock.set(NOW)
    actor = await admin_user(sessionmaker)
    day = NOW.date() - dt.timedelta(days=1)
    provider = provider_for(settings, frozen_clock)
    provider.record_transaction(
        "provider-only", amount_paise=100, kind="capture", status="captured", on_date=day
    )
    ctx = SimpleNamespace(
        settings=settings,
        sessions=sessionmaker,
        clock=frozen_clock,
        claim=SimpleNamespace(action_type="RECONCILE", original_run_at=NOW),
        renew=lambda: _true(),
        mark_done=lambda *args, **kwargs: None,
    )
    result = await reconcile(ctx)  # type: ignore[arg-type]
    assert result.result is not None and result.result["mismatched"] == 1
    async with UnitOfWork(sessionmaker) as uow:
        item = (await uow.session.execute(select(ReconciliationItem))).scalar_one()
        assert item.item_type == "missing_in_ledger"
        alerts = await admin.alerts(uow.session, actor=actor)
        assert (
            len(alerts) == 1 and alerts[0]["details"]["catalogue_type"] == "reconciliation_mismatch"
        )
    replay = await reconcile(ctx)  # type: ignore[arg-type]
    assert replay.result is not None and replay.result["replayed"] is True


async def _true() -> bool:
    return True


def handler_context(session: Any, clock: Any, action: str, entity: uuid.UUID) -> Any:
    return SimpleNamespace(
        session=session,
        clock=clock,
        settings=SettingsStub(),
        claim=SimpleNamespace(action_type=action, entity_id=entity),
        fence=_true,
        done=lambda **result: HandlerResult(result=result),
        noop=lambda note: HandlerResult(result={"noop": note}, noop=True),
    )


@pytest.mark.parametrize(
    ("days", "job_type", "requested", "cap", "expected", "hold"),
    [
        (1, "per_day", "per_day_tranche", 30, "full_upfront", 5),
        (3, "per_day", "full_upfront", 30, "full_upfront", 5),
        (10, "per_day", "full_upfront", 30, "per_day_tranche", 5),
        (1, "per_hour", "per_day_tranche", 30, "full_upfront", 5),
        (3, "per_day", "full_upfront", 5, "per_day_tranche", 5),
        (1, "per_day", "full_upfront", 3, "full_upfront", 3),
    ],
)
async def test_funding_mode_edges(
    days: int, job_type: str, requested: str, cap: int, expected: str, hold: int
) -> None:
    terms = await financial_terms(
        SettingsStub(PROVIDER_MAX_HOLD_DAYS=cap),
        requested_plan=requested,
        job_type=job_type,
        days=days,
        mock=True,
    )
    assert terms["funding_plan_effective"] == expected
    assert terms["hold_buffer_days"] == hold


async def test_hourly_checkout_uses_one_funded_cap(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, hourly=True, plan="per_day_tranche")
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    assert len(initial["orders"]) == 1
    assert initial["orders"][0]["breakdown"]["total_paise"] == 48000
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 48000)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.kind == "hourly" and row.status == "FUNDED" and row.session_id is not None
        from app.modules.payments.cancellation import _arrived

        session = await uow.session.raw.get_one(HourlySession, row.session_id)
        shift = session.scheduled_start_at
        session.clock_in_at = shift - dt.timedelta(minutes=1)
        session.clock_in_confirmed_at = shift
        session.status = "CLOCKED_IN"
        assert not await _arrived(uow.session, session, shift)
        uow.session.raw.add(
            HourlySessionEvent(
                assignment_id=ids["assignment"],
                session_id=session.id,
                event_key=f"confirm:{session.id}:system",
                after_status="CLOCKED_IN",
                actor_type="system",
                created_at=shift,
            )
        )
        await uow.session.flush()
        assert not await _arrived(uow.session, session, shift)
        uow.session.raw.add(
            HourlySessionEvent(
                assignment_id=ids["assignment"],
                session_id=session.id,
                event_key=f"confirm:{session.id}:employer",
                after_status="CLOCKED_IN",
                actor_type="employer",
                actor_id=ids["employer"],
                created_at=shift,
            )
        )
        await uow.session.flush()
        # A bare employer-actor event is not the service's explicit confirmation (D-16-P).
        assert not await _arrived(uow.session, session, shift)
        # The service records an employer confirmation as clock_in_confirmed_by/_at.
        session.clock_in_confirmed_by = "employer"
        await uow.session.flush()
        assert await _arrived(uow.session, session, shift)


async def test_concurrent_release_and_crash_recovery_yield_one_payout(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    gate = asyncio.Event()

    async def attempt() -> list[uuid.UUID]:
        await gate.wait()
        async with UnitOfWork(sessionmaker) as uow:
            rows = await settlement.release_tranche(
                uow.session,
                tranche_id=tranche,
                worker_amount=1000,
                reason="simultaneous",
                actor=ids["employer"],
                now=frozen_clock.now(),
                refund_remainder=False,
            )
        return [row.id for row in rows]

    first, second = asyncio.create_task(attempt()), asyncio.create_task(attempt())
    gate.set()
    results = await asyncio.gather(first, second)
    assert results[0] == results[1] and len(results[0]) == 1
    # No publisher existed for the committed intent; a fresh worker recovers it.
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        assert len(operations) == 1 and operations[0].status == "SUBMITTED"
        reference = operations[0].provider_reference
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=operations[0].operation_key,
        provider_reference=reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.status == "RELEASED" and row.released_to_worker_paise == 1000
    for kind in ("RELEASE", "REFUND"):
        await _independent_postgres_release_refund_race_never_overspends(
            sessionmaker, frozen_clock, test_settings, tmp_path, kind
        )


async def test_unknown_release_lookup_keeps_original_reference_until_final_webhook(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    monkeypatch: Any,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    original = dispatcher.external

    async def lost_once(action: Any, config: Any, clock: Any = None) -> ProviderEvidence:
        evidence = await original(action, config, clock)
        if action["kind"] == "settlement":
            return ProviderEvidence(
                ProviderOutcome.LOST_RESPONSE, evidence.provider_reference, "response_lost"
            )
        return evidence

    monkeypatch.setattr(dispatcher, "external", lost_once)
    async with UnitOfWork(sessionmaker) as uow:
        rows = await settlement.release_tranche(
            uow.session,
            tranche_id=tranche,
            worker_amount=1000,
            reason="lost-response",
            actor=ids["employer"],
            now=frozen_clock.now(),
            refund_remainder=False,
        )
        operation_id = rows[0].id
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "UNKNOWN" and operation.provider_reference
        reference, key = operation.provider_reference, operation.operation_key
    frozen_clock.advance(seconds=30)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "UNKNOWN" and operation.provider_reference == reference
        assert operation.confirmed_amount_paise is None
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=key,
        provider_reference=reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "CONFIRMED" and operation.confirmed_amount_paise == 1000


@pytest.mark.parametrize("run_cutoff", [True, False])
async def test_rolling_cutoff_then_24h_cancels_only_remaining_days(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    run_cutoff: bool,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, days=3, plan="per_day_tranche")
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    first = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, first, 60000)
    async with UnitOfWork(sessionmaker) as uow:
        second = await uow.session.scalar(
            select(EscrowTranche).where(
                EscrowTranche.assignment_id == ids["assignment"],
                EscrowTranche.work_day_id == ids["days"][1],
            )
        )
        prior = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        prior.status = "WORK_FINISHED"
        prior.work_finished_at = prior.scheduled_end_at
        cutoff = second.funding_deadline
        second_id = second.id
    frozen_clock.set(cutoff)
    if run_cutoff:
        async with UnitOfWork(sessionmaker) as uow:
            result = await handlers.rolling(
                handler_context(uow.session, frozen_clock, "NEXT_DAY_FUNDING_EXPIRE", second_id)
            )
            assert result.result == {"status": "UNFUNDED"}
    frozen_clock.advance(seconds=86400)
    async with UnitOfWork(sessionmaker) as uow:
        result = await handlers.rolling(
            handler_context(uow.session, frozen_clock, "UNFUNDED_JOB_CANCEL", second_id)
        )
        assert result.result == {"cancelled": True}
    async with UnitOfWork(sessionmaker) as uow:
        prior = await uow.session.raw.get_one(WorkDay, ids["days"][0])
        remaining = [await uow.session.raw.get_one(WorkDay, day) for day in ids["days"][1:]]
        job = await uow.session.raw.get_one(Job, ids["job"])
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        assert prior.status == "WORK_FINISHED"
        assert all(day.status == "CANCELLED" for day in remaining)
        assert job.status == "CANCELLED" and assignment.status == "cancelled"
        events = (
            (
                await uow.session.execute(
                    select(HonourEvent).where(
                        HonourEvent.user_id == ids["employer"],
                        HonourEvent.event_type == "funding_missed",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1 and events[0].idempotency_key.startswith(
            f"funding_missed:funding_obligation:{second_id}:"
        )


async def test_hold_warning_notifies_employer_and_extends_with_provider_cap(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 60000)
    admin_id = await admin_user(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.hold_until is not None
        old_hold = row.hold_until
    frozen_clock.set(old_hold)
    with pytest.raises(Conflict) as expired:
        async with UnitOfWork(sessionmaker) as uow:
            await settlement.reserve(
                uow.session,
                tranche_id=tranche,
                kind="RELEASE",
                amount_paise=1,
                occurrence="expired-hold",
                actor_id=ids["employer"],
                now=frozen_clock.now(),
            )
    assert expired.value.details["reason"] == "provider_hold_expired"
    frozen_clock.set(old_hold - dt.timedelta(hours=24))
    async with UnitOfWork(sessionmaker) as uow:
        await handlers.hold_warning(
            handler_context(uow.session, frozen_clock, "HOLD_EXPIRY_WARNING", tranche)
        )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.hold_until is not None and row.hold_until > old_hold
        call = (
            await uow.session.execute(select(ProviderCall).where(ProviderCall.operation == "hold"))
        ).scalar_one()
        assert call.status == "succeeded"
        alerts = await admin.alerts(uow.session, actor=admin_id)
        assert any(alert["details"]["catalogue_type"] == "hold_expiry_warning" for alert in alerts)
        notification = (
            await uow.session.execute(
                select(Notification).where(
                    Notification.user_id == ids["employer"],
                    Notification.notification_type == "hold_expiry_warning",
                )
            )
        ).scalar_one()
        assert notification.language == "en"


async def test_capture_rejects_wrong_provider_account_and_refunds(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    async with UnitOfWork(sessionmaker) as uow:
        order = await uow.session.scalar(
            select(FundingOrder).where(FundingOrder.tranche_id == tranche)
        )
        reference = order.provider_order_id
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="payment.captured",
        order_id=reference,
        payment_id="wrong-account",
        provider_account_id="not-the-worker-account",
        amount_paise=60000,
        currency="INR",
    )
    await publish(sessionmaker, settings, frozen_clock)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        capture_row = (await uow.session.execute(select(PaymentCapture))).scalar_one()
        assert capture_row.disposition == "LATE_REFUND_REQUIRED"
        refund = (await uow.session.execute(select(PaymentOperation))).scalar_one()
        assert refund.kind == "REFUND" and refund.requested_amount_paise == 60000


async def test_failed_checkout_expires_tranche_and_retries_in_window(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    first = initial["orders"][0]["order_id"]
    async with UnitOfWork(sessionmaker) as uow:
        order = await uow.session.raw.get_one(FundingOrder, uuid.UUID(first))
        reference = order.provider_order_id
    await event(sessionmaker, settings, frozen_clock, kind="payment.failed", order_id=reference)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.status == "EXPIRED"
        order = await uow.session.raw.get_one(FundingOrder, uuid.UUID(first))
        assert order.status == "FAILED"
    second = await checkout(sessionmaker, frozen_clock, ids)
    assert second["orders"][0]["order_id"] != first
    assert second["orders"][0]["status"] == "REQUESTED"
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.status == "PENDING_FUNDING"


async def test_generic_release_failure_reserves_and_alerts_after_three(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    admin_id = await admin_user(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await settlement.release_tranche(
                uow.session,
                tranche_id=tranche,
                worker_amount=1000,
                reason="failure",
                actor=ids["employer"],
                now=frozen_clock.now(),
                refund_remainder=False,
            )
        )[0]
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
        reference = operation.provider_reference
    for _ in range(3):
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind="release.failed",
            operation_key=operation.operation_key,
            provider_reference=reference,
            status="provider_failed",
        )
        await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
        assert operation.status == "UNKNOWN" and operation.provider_reference == reference
        assert operation.next_retry_at is not None
        assert (await uow.session.raw.get_one(EscrowTranche, tranche)).status == "RELEASING"
        alerts = await admin.alerts(uow.session, actor=admin_id)
        assert any(alert["details"].get("code") == "provider_failure_threshold" for alert in alerts)


async def test_worker_crash_after_commit_recovers_same_release_key(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    monkeypatch: Any,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await settlement.release_tranche(
                uow.session,
                tranche_id=tranche,
                worker_amount=1000,
                reason="crash",
                actor=ids["employer"],
                now=frozen_clock.now(),
                refund_remainder=False,
            )
        )[0]
        operation_id = operation.id
    original = dispatcher.external

    class WorkerCrash(BaseException):
        pass

    async def crash(action: Any, config: Any, clock: Any = None) -> ProviderEvidence:
        if action["kind"] == "settlement":
            raise WorkerCrash()
        return await original(action, config, clock)

    monkeypatch.setattr(dispatcher, "external", crash)
    with pytest.raises(WorkerCrash):
        await OutboxPublisher(sessionmaker, settings, frozen_clock, cast(Any, Redis())).run_once(
            batch_size=100
        )
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "SUBMITTED" and operation.provider_reference is None
    monkeypatch.setattr(dispatcher, "external", original)
    frozen_clock.advance(seconds=settings.notification_claim_lease_seconds + 1)
    await publish(sessionmaker, settings, frozen_clock)
    frozen_clock.advance(seconds=120)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "SUBMITTED" and operation.provider_reference
        assert (await uow.session.execute(select(PaymentOperation))).scalars().all() == [operation]
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=operation.operation_key,
        provider_reference=operation.provider_reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    assert provider_for(settings, frozen_clock).logical_effects == 1


async def test_two_admins_cannot_create_two_manual_payouts(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    actors = [await admin_user(sessionmaker), await admin_user(sessionmaker)]
    gate = asyncio.Event()

    async def attempt(actor: uuid.UUID) -> dict[str, Any] | str:
        await gate.wait()
        try:
            async with UnitOfWork(sessionmaker) as uow:
                result = await admin.manual(
                    uow.session,
                    tranche_id=tranche,
                    kind="release",
                    amount=1000,
                    reason="same payout",
                    actor=actor,
                    now=frozen_clock.now(),
                    settings=SettingsStub(),
                )
        except Conflict:
            return "conflict"
        return result

    first, second = [asyncio.create_task(attempt(actor)) for actor in actors]
    gate.set()
    results = await asyncio.gather(first, second)
    assert sum(isinstance(result, dict) for result in results) == 1
    assert results.count("conflict") == 1
    async with UnitOfWork(sessionmaker) as uow:
        operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        assert len(operations) == 1 and operations[0].requested_amount_paise == 1000


async def test_split_failed_leg_retries_without_repeating_confirmed_leg(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    async with UnitOfWork(sessionmaker) as uow:
        rows = await settlement.release_tranche(
            uow.session,
            tranche_id=tranche,
            worker_amount=700,
            reason="split-retry",
            actor=ids["employer"],
            now=frozen_clock.now(),
        )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        release = next(row for row in rows if row.kind == "RELEASE")
        refund = next(row for row in rows if row.kind == "REFUND")
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=release.operation_key,
        provider_reference=release.provider_reference,
        amount_paise=700,
    )
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="refund.failed",
        operation_key=refund.operation_key,
        provider_reference=refund.provider_reference,
        status="provider_failed",
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        release = await uow.session.raw.get_one(PaymentOperation, release.id)
        refund = await uow.session.raw.get_one(PaymentOperation, refund.id)
        assert release.status == "CONFIRMED" and refund.status == "UNKNOWN"
        assert (
            await uow.session.raw.get_one(WorkDay, ids["days"][0])
        ).payment_state == "PARTIALLY_PAID"
    frozen_clock.advance(seconds=30)
    await publish(sessionmaker, settings, frozen_clock)
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="refund.processed",
        operation_key=refund.operation_key,
        provider_reference=refund.provider_reference,
        amount_paise=300,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2 and all(row.status == "CONFIRMED" for row in rows)
        assert (await uow.session.raw.get_one(WorkDay, ids["days"][0])).payment_state == "SETTLED"


async def test_checkout_http_returns_202_then_ready_on_poll(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    test_database_url: str,
) -> None:
    settings = app_settings(settings_for(test_settings, tmp_path))
    ids = await booking(sessionmaker, frozen_clock)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        auth = headers(settings, ids["employer"], ids["employer_session"], frozen_clock)
        path = f"/api/v1/jobs/{ids['job']}/funding/orders"
        missing = await client.post(path, headers=auth)
        assert missing.status_code == 400
        first = await client.post(path, headers={**auth, "Idempotency-Key": "funding-http-1"})
        assert first.status_code == 202, first.text
        order = first.json()["orders"][0]
        assert order["checkout"] is None and order["status_url"]
        poll = await client.get(order["status_url"], headers=auth)
        assert poll.status_code == 200 and poll.json()["order"]["status"] == "REQUESTED"
        await publish(sessionmaker, settings, frozen_clock)
        replay = await client.post(path, headers={**auth, "Idempotency-Key": "funding-http-1"})
        assert replay.status_code == 202 and replay.json() == first.json()
        ready_response = await client.post(
            path, headers={**auth, "Idempotency-Key": "funding-http-2"}
        )
        assert ready_response.status_code == 200 and ready_response.json()["status"] == "ready"
        assert ready_response.json()["orders"][0]["checkout"]["url"]
        poll = await client.get(order["status_url"], headers=auth)
        assert poll.status_code == 200 and poll.json()["order"]["checkout"]["order_id"]
    await _p14_lifecycle_executes_as_restricted_mokama_app(
        sessionmaker, frozen_clock, test_settings, tmp_path, test_database_url
    )


async def test_provider_outage_recovers_same_operation_after_status_lookup(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    monkeypatch: Any,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await settlement.release_tranche(
                uow.session,
                tranche_id=tranche,
                worker_amount=1000,
                reason="outage",
                actor=ids["employer"],
                now=frozen_clock.now(),
                refund_remainder=False,
            )
        )[0]
        operation_id = operation.id
    original = dispatcher.external

    async def outage(action: Any, config: Any, clock: Any = None) -> ProviderEvidence:
        if action["kind"] == "settlement":
            raise RuntimeError("provider outage")
        return await original(action, config, clock)

    monkeypatch.setattr(dispatcher, "external", outage)
    failed = await OutboxPublisher(
        sessionmaker, settings, frozen_clock, cast(Any, Redis())
    ).run_once(batch_size=100)
    assert failed["failed"] == 1
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "UNKNOWN" and operation.provider_reference is None
    monkeypatch.setattr(dispatcher, "external", original)
    frozen_clock.advance(seconds=300)
    await publish(sessionmaker, settings, frozen_clock)
    frozen_clock.advance(seconds=300)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "UNKNOWN" and operation.provider_reference
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=operation.operation_key,
        provider_reference=operation.provider_reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    assert provider_for(settings, frozen_clock).logical_effects == 1


async def test_funding_window_reminder_and_expiry_reopen_before_shift(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    frozen_clock.advance(seconds=3600)
    async with UnitOfWork(sessionmaker) as uow:
        result = await handlers.funding_reminder(
            handler_context(uow.session, frozen_clock, "FUNDING_REMINDER", ids["assignment"])
        )
        assert result.result == {"reminded": True}
    frozen_clock.advance(seconds=3600)
    async with UnitOfWork(sessionmaker) as uow:
        result = await handlers.funding_window_expire(
            handler_context(uow.session, frozen_clock, "FUNDING_WINDOW_EXPIRE", ids["assignment"])
        )
        assert result.result == {"status": "OPEN"}
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        job = await uow.session.raw.get_one(Job, ids["job"])
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert assignment.status == "expired" and job.status == "OPEN" and row.status == "EXPIRED"
        assert await uow.session.scalar(
            select(AuditLog.id).where(AuditLog.action == "payment.funding_window_expired")
        )
    async with UnitOfWork(sessionmaker) as uow:
        replay = await handlers.funding_window_expire(
            handler_context(uow.session, frozen_clock, "FUNDING_WINDOW_EXPIRE", ids["assignment"])
        )
        assert replay.noop is True


async def test_order_expiry_allows_a_new_checkout_in_the_funding_window(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    first = uuid.UUID(initial["orders"][0]["order_id"])
    frozen_clock.advance(seconds=1800)
    async with UnitOfWork(sessionmaker) as uow:
        result = await handlers.order_expire(
            handler_context(uow.session, frozen_clock, "TRANCHE_FUNDING_EXPIRE", first)
        )
        assert result.result == {"status": "EXPIRED"}
    async with UnitOfWork(sessionmaker) as uow:
        order = await uow.session.raw.get_one(FundingOrder, first)
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert order.status == "EXPIRED" and row.status == "EXPIRED"
    second = await checkout(sessionmaker, frozen_clock, ids)
    assert second["orders"][0]["order_id"] != str(first)
    assert second["orders"][0]["status"] == "REQUESTED"
    async with UnitOfWork(sessionmaker) as uow:
        replay = await handlers.order_expire(
            handler_context(uow.session, frozen_clock, "TRANCHE_FUNDING_EXPIRE", first)
        )
        assert replay.noop is True


async def test_stuck_payment_queue_and_admin_retry_reuse_the_provider_lookup(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    actor = await admin_user(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await settlement.release_tranche(
                uow.session,
                tranche_id=tranche,
                worker_amount=1000,
                reason="stuck",
                actor=ids["employer"],
                now=frozen_clock.now(),
                refund_remainder=False,
            )
        )[0]
        operation_id = operation.id
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        row.updated_at = frozen_clock.now()
    frozen_clock.advance(seconds=1801)
    async with UnitOfWork(sessionmaker) as uow:
        result = await handlers.stuck(
            handler_context(uow.session, frozen_clock, "TRANCHE_STUCK_CHECK", tranche)
        )
        assert result.result == {"stuck": True}
        assert [row["id"] for row in await admin.stuck(uow.session, now=frozen_clock.now())] == [
            str(tranche)
        ]
        await uow.session.flush()
        assert await admin.alerts(uow.session, actor=actor)
    async with UnitOfWork(sessionmaker) as uow:
        retry = await admin.retry(
            uow.session,
            operation_id=operation_id,
            actor=actor,
            reason="verify",
            now=frozen_clock.now(),
        )
        assert retry == {"operations": [str(operation_id)]}
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.status == "SUBMITTED" and operation.provider_reference
        assert (await uow.session.execute(select(PaymentOperation))).scalars().all() == [operation]
    assert provider_for(settings, frozen_clock).logical_effects == 1


async def _p14_rows(session: Any, statement: Any) -> list[Any]:
    return list((await session.execute(statement)).scalars().all())


async def _assert_p14_principal_ledger(
    session: Any, tranche_id: uuid.UUID, *, captured: int, released: int, refunded: int
) -> None:
    captures = await _p14_rows(
        session, select(PaymentCapture).where(PaymentCapture.tranche_id == tranche_id)
    )
    assert len(captures) == 1 and captures[0].disposition == "APPLIED"
    assert captures[0].actual_paise == captured
    operations = await _p14_rows(
        session, select(PaymentOperation).where(PaymentOperation.tranche_id == tranche_id)
    )
    assert all(row.capture_id == captures[0].id and row.status == "CONFIRMED" for row in operations)
    assert {row.kind: row.confirmed_amount_paise for row in operations} == {
        kind: amount for kind, amount in (("RELEASE", released), ("REFUND", refunded)) if amount
    }
    assert len(operations) == sum(bool(amount) for amount in (released, refunded))
    groups = await _p14_rows(
        session, select(LedgerGroup).where(LedgerGroup.tranche_id == tranche_id)
    )
    expected = {"P1": captured}
    if released:
        expected.update(P2=released, P3=released)
    if refunded:
        expected["P4"] = refunded
    assert len(groups) == len(expected) and {group.phase for group in groups} == set(expected)
    accounts = {
        "P1": (("EMPLOYER_PAID_IN", "debit"), ("ESCROW_HELD", "credit")),
        "P2": (("ESCROW_HELD", "debit"), ("WORKER_PAYABLE", "credit")),
        "P3": (("WORKER_PAYABLE", "debit"), ("WORKER_PAID_OUT", "credit")),
        "P4": (("ESCROW_HELD", "debit"), ("EMPLOYER_REFUNDED", "credit")),
    }
    totals: dict[str, int] = {}
    for group in groups:
        assert group.status == "posted" and group.posted_at == group.occurred_at
        assert group.assignment_id == captures[0].assignment_id
        if group.phase == "P1":
            assert group.capture_id == captures[0].id and group.operation_id is None
        else:
            kind = "REFUND" if group.phase == "P4" else "RELEASE"
            assert group.capture_id is None
            assert group.operation_id == next(row.id for row in operations if row.kind == kind)
        entries = await _p14_rows(
            session,
            select(LedgerEntry)
            .where(LedgerEntry.entry_group_id == group.id)
            .order_by(LedgerEntry.line_no),
        )
        assert [(row.account, row.direction) for row in entries] == list(accounts[group.phase])
        assert [row.line_no for row in entries] == [0, 1]
        assert all(
            row.tranche_id == tranche_id and row.amount_paise == expected[group.phase]
            for row in entries
        )
        assert sum(row.amount_paise for row in entries if row.direction == "debit") == sum(
            row.amount_paise for row in entries if row.direction == "credit"
        )
        for row in entries:
            totals[row.account] = totals.get(row.account, 0) + row.amount_paise * (
                1 if row.direction == "credit" else -1
            )
    assert totals["ESCROW_HELD"] == captured - released - refunded
    assert totals["EMPLOYER_PAID_IN"] == -captured
    assert totals.get("WORKER_PAID_OUT", 0) == released
    assert totals.get("EMPLOYER_REFUNDED", 0) == refunded
    assert totals.get("WORKER_PAYABLE", 0) == 0
    assert sum(totals.values()) == 0


async def _independent_postgres_release_refund_race_never_overspends(
    sessionmaker: Any,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    first_kind: str,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    baseline = provider_for(settings, frozen_clock).logical_effects
    held, release = asyncio.Event(), asyncio.Event()
    holder_pid = 0
    transactions: dict[str, tuple[int, int]] = {}

    async def holder() -> None:
        nonlocal holder_pid
        async with UnitOfWork(sessionmaker) as uow:
            holder_pid, xid = (
                await uow.session.execute(text("SELECT pg_backend_pid(), txid_current()::bigint"))
            ).one()
            transactions["holder"] = (holder_pid, xid)
            await uow.session.scalar(
                select(BookingAssignment)
                .where(BookingAssignment.id == ids["assignment"])
                .with_for_update()
            )
            held.set()
            await release.wait()

    async def wait_for_waiters(count: int) -> set[int]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        observed: set[int] = set()
        while loop.time() < deadline:
            async with UnitOfWork(sessionmaker) as observer:
                observed = set(
                    (
                        await observer.session.execute(
                            text(
                                "WITH RECURSIVE waiting(pid) AS ("
                                "SELECT pid FROM pg_stat_activity WHERE datname=current_database() "
                                "AND :holder = ANY(pg_blocking_pids(pid)) UNION "
                                "SELECT activity.pid FROM pg_stat_activity AS activity "
                                "JOIN waiting ON waiting.pid = ANY(pg_blocking_pids(activity.pid)) "
                                "WHERE activity.datname=current_database()) SELECT pid FROM waiting"
                            ),
                            {"holder": holder_pid},
                        )
                    )
                    .scalars()
                    .all()
                )
            if len(observed) >= count:
                return observed
            await asyncio.sleep(0.01)
        raise AssertionError(f"expected {count} PostgreSQL lock waiters, observed {observed}")

    async def attempt(kind: str, amount: int) -> tuple[str, int] | Conflict:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                pid, xid = (
                    await uow.session.execute(
                        text("SELECT pg_backend_pid(), txid_current()::bigint")
                    )
                ).one()
                transactions.setdefault(kind, (pid, xid))
                rows = await settlement.reserve(
                    uow.session,
                    tranche_id=tranche,
                    kind=kind,
                    amount_paise=amount,
                    occurrence=f"race:{kind}",
                    actor_id=ids["employer"],
                    now=frozen_clock.now(),
                )
            return kind, sum(row.requested_amount_paise for row in rows)
        except Conflict as exc:
            return exc

    holder_task = asyncio.create_task(holder())
    await held.wait()
    second_kind = "REFUND" if first_kind == "RELEASE" else "RELEASE"
    first = asyncio.create_task(attempt(first_kind, 700))
    tasks: list[asyncio.Task[tuple[str, int] | Conflict]] = [first]
    try:
        assert await wait_for_waiters(1) == {transactions[first_kind][0]}
        second = asyncio.create_task(attempt(second_kind, 600))
        tasks.append(second)
        assert await wait_for_waiters(2) == {
            transactions[first_kind][0],
            transactions[second_kind][0],
        }
    finally:
        release.set()
        await holder_task
        await asyncio.gather(*tasks, return_exceptions=True)
    assert len({pid for pid, _ in transactions.values()}) == 3
    assert len({xid for _, xid in transactions.values()}) == 3
    results = await asyncio.gather(*tasks)
    assert results[0] == (first_kind, 700)
    assert isinstance(results[1], Conflict)
    assert results[1].details["reason"] == "capture_capacity_exceeded"
    async with UnitOfWork(sessionmaker) as uow:
        assert await settlement.capacity(uow.session, tranche) == (1000, 700)
        operations = await _p14_rows(
            uow.session, select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
        )
        assert len(operations) == 1 and operations[0].kind == first_kind
        operation = operations[0]
        assert operation.status == "REQUESTED" and operation.requested_amount_paise == 700
        assert operation.capture_id is not None and operation.confirmed_amount_paise is None
        capture_id = operation.capture_id
        assert await settlement.capacity(uow.session, tranche, capture_id) == (1000, 700)
        call = (
            await uow.session.execute(
                select(ProviderCall).where(ProviderCall.idempotency_ref == operation.operation_key)
            )
        ).scalar_one()
        assert call.status == "pending" and call.attempts == 0
    replay = await attempt(second_kind, 600)
    assert isinstance(replay, Conflict) and replay.details["reason"] == "capture_capacity_exceeded"
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
        assert operation.status == "SUBMITTED" and operation.provider_reference
        assert await settlement.capacity(uow.session, tranche, capture_id) == (1000, 700)
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.failed" if first_kind == "RELEASE" else "refund.failed",
        operation_key=operation.operation_key,
        provider_reference=operation.provider_reference,
        status="provider_failed",
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
        assert operation.status == "UNKNOWN" and operation.confirmed_amount_paise is None
        assert await settlement.capacity(uow.session, tranche) == (1000, 700)
        assert await settlement.capacity(uow.session, tranche, capture_id) == (1000, 700)
        assert (
            await uow.session.scalar(
                select(LedgerGroup.id).where(LedgerGroup.operation_id == operation.id)
            )
            is None
        )
    replay = await attempt(second_kind, 600)
    assert isinstance(replay, Conflict) and replay.details["reason"] == "capture_capacity_exceeded"
    final = "release.settled" if first_kind == "RELEASE" else "refund.processed"
    for suffix in ("final", "duplicate"):
        await event(
            sessionmaker,
            settings,
            frozen_clock,
            kind=final,
            event_id=f"race:{tranche}:{suffix}",
            operation_key=operation.operation_key,
            provider_reference=operation.provider_reference,
            amount_paise=700,
        )
        await publish(sessionmaker, settings, frozen_clock)
    replay = await attempt(second_kind, 600)
    assert isinstance(replay, Conflict) and replay.details["reason"] == "capture_capacity_exceeded"
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
        assert operation.status == "CONFIRMED" and operation.confirmed_amount_paise == 700
        assert operation.confirmed_at is not None and operation.provider_reference
        assert await settlement.capacity(uow.session, tranche) == (1000, 700)
        assert await settlement.capacity(uow.session, tranche, capture_id) == (1000, 700)
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert (row.released_to_worker_paise, row.refunded_to_employer_paise) == (
            (700, 0) if first_kind == "RELEASE" else (0, 700)
        )
        assert row.status == ("PARTIALLY_RELEASED" if first_kind == "RELEASE" else "FUNDED")
        assert (
            len(
                await _p14_rows(
                    uow.session,
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche),
                )
            )
            == 1
        )
        calls = await _p14_rows(
            uow.session,
            select(ProviderCall).where(
                ProviderCall.tranche_id == tranche, ProviderCall.operation != "create_order"
            ),
        )
        assert len(calls) == 1 and calls[0].status == "succeeded" and calls[0].attempts == 1
        attempts = await _p14_rows(
            uow.session,
            select(PaymentProviderAttempt).where(
                PaymentProviderAttempt.operation_key == operation.operation_key
            ),
        )
        assert len(attempts) == 1 and attempts[0].provider == "mock"
        assert (
            attempts[0].outcome == "accepted"
            and attempts[0].provider_reference == operation.provider_reference
        )
        assert attempts[0].request["kind"] == first_kind
        assert attempts[0].request["amount_paise"] == 700
        await _assert_p14_principal_ledger(
            uow.session,
            tranche,
            captured=1000,
            released=700 if first_kind == "RELEASE" else 0,
            refunded=700 if first_kind == "REFUND" else 0,
        )
    assert provider_for(settings, frozen_clock).logical_effects == baseline + 1


async def test_reconciliation_matches_and_reports_amount_and_status_mismatches(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, days=3)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    for index, order in enumerate(initial["orders"]):
        await capture(
            sessionmaker,
            settings,
            frozen_clock,
            ids,
            uuid.UUID(order["tranche_id"]),
            60000,
            event_id=f"reconcile-{index}",
        )
    async with UnitOfWork(sessionmaker) as uow:
        captures = (
            (await uow.session.execute(select(PaymentCapture).order_by(PaymentCapture.id)))
            .scalars()
            .all()
        )
        references = [row.provider_payment_id for row in captures]
        assert len(references) == 3
    provider = provider_for(settings, frozen_clock)
    for reference, amount, status in zip(
        references, (60000, 59999, 60000), ("captured", "captured", "pending"), strict=True
    ):
        provider.record_transaction(
            reference, amount_paise=amount, kind="capture", status=status, on_date=NOW.date()
        )
    frozen_clock.set(NOW + dt.timedelta(days=1))
    ctx = SimpleNamespace(
        settings=settings,
        sessions=sessionmaker,
        clock=frozen_clock,
        claim=SimpleNamespace(action_type="RECONCILE", original_run_at=frozen_clock.now()),
        renew=_true,
        mark_done=lambda *args, **kwargs: None,
    )
    result = await reconcile(ctx)  # type: ignore[arg-type]
    assert result.result is not None
    assert (result.result["matched"], result.result["mismatched"]) == (1, 2)
    async with UnitOfWork(sessionmaker) as uow:
        runs = await admin.reconciliation(uow.session)
        assert len(runs) == 1 and runs[0]["status"] == "completed"
        items = await admin.reconciliation(uow.session, run_id=uuid.UUID(runs[0]["id"]))
        assert {item["type"] for item in items} == {"amount_mismatch", "status_mismatch"}


async def _p5_provider_reported_fee_is_append_only_and_separate_from_wage(
    sessionmaker: Any, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    admin_id = await admin_user(sessionmaker)
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000, gateway_fee=7)
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000, gateway_fee=7)
    async with UnitOfWork(sessionmaker) as uow:
        order = await uow.session.scalar(
            select(FundingOrder).where(FundingOrder.tranche_id == tranche)
        )
        assert order is not None and order.provider_order_id is not None
        reference = order.provider_order_id
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="payment.captured",
        event_id="fee-reference-alias",
        order_id=reference,
        provider_reference=f"pay:{reference}",
        amount_paise=1000,
        currency="INR",
        gateway_fee_paise=7,
        occurred_at=frozen_clock.now().isoformat().replace("+00:00", "Z"),
    )
    await publish(sessionmaker, settings, frozen_clock)
    await capture(
        sessionmaker,
        settings,
        frozen_clock,
        ids,
        tranche,
        1000,
        event_id="fee-contradiction",
        gateway_fee=8,
    )
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.gateway_fee_paise == 0 and row.amount_paise == 1000
        assert await settlement.capacity(uow.session, tranche) == (1000, 0)
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(group.phase for group in groups) == ["P1", "P5"]
        p5 = next(group for group in groups if group.phase == "P5")
        assert p5.capture_id is not None and p5.operation_id is None
        entries = (
            (
                await uow.session.execute(
                    select(LedgerEntry)
                    .where(LedgerEntry.entry_group_id == p5.id)
                    .order_by(LedgerEntry.line_no)
                )
            )
            .scalars()
            .all()
        )
        assert [(line.account, line.direction, line.amount_paise) for line in entries] == [
            ("GATEWAY_FEE", "debit", 7),
            ("PLATFORM_FEE_CLEARING", "credit", 7),
        ]
        alerts = await admin.alerts(uow.session, actor=admin_id)
        assert (
            len(
                [
                    item
                    for item in alerts
                    if item["details"]["catalogue_type"] == "gateway_fee_reported"
                ]
            )
            == 1
        )
        assert (
            len(
                [
                    item
                    for item in alerts
                    if item["details"]["catalogue_type"] == "gateway_fee_conflict"
                ]
            )
            == 1
        )
    async with UnitOfWork(sessionmaker) as uow:
        await settlement.release_tranche(
            uow.session,
            tranche_id=tranche,
            worker_amount=1000,
            reason="full wage",
            actor=ids["employer"],
            now=frozen_clock.now(),
            refund_remainder=False,
        )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
            )
        ).scalar_one()
        assert operation.requested_amount_paise == 1000
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        operation_key=operation.operation_key,
        provider_reference=operation.provider_reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert row.released_to_worker_paise == 1000 and row.gateway_fee_paise == 0
        assert await settlement.capacity(uow.session, tranche) == (1000, 1000)
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.tranche_id == tranche)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(group.phase for group in groups) == ["P1", "P2", "P3", "P5"]
        for group in groups:
            lines = (
                (
                    await uow.session.execute(
                        select(LedgerEntry).where(LedgerEntry.entry_group_id == group.id)
                    )
                )
                .scalars()
                .all()
            )
            assert sum(line.amount_paise for line in lines if line.direction == "debit") == sum(
                line.amount_paise for line in lines if line.direction == "credit"
            )


async def _p14_lifecycle_executes_as_restricted_mokama_app(
    sessionmaker: Any,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    test_database_url: str,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, days=2, wage=1000)
    owner, runtime, _ = await _runtime_engine(test_database_url)
    sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(sessions) as uow:
            assert tuple(
                (await uow.session.execute(text("SELECT current_user, session_user"))).one()
            ) == ("mokama_app", "mokama_app")
        initial = await ready(sessions, settings, frozen_clock, ids)
        assert initial["status"] == "pending" and len(initial["orders"]) == 2
        tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
        split_tranche = uuid.UUID(initial["orders"][1]["tranche_id"])
        tranche_ids = [tranche, split_tranche]
        order_ids = [uuid.UUID(row["order_id"]) for row in initial["orders"]]
        ready_result = await checkout(sessions, frozen_clock, ids)
        assert ready_result["status"] == "ready"
        assert {row["order_id"] for row in ready_result["orders"]} == {
            str(row) for row in order_ids
        }
        for tranche_id in tranche_ids:
            await capture(
                sessions,
                settings,
                frozen_clock,
                ids,
                tranche_id,
                1000,
                event_id=f"restricted-capture:{tranche_id}",
            )
        baseline = provider_for(settings, frozen_clock).logical_effects
        async with UnitOfWork(sessions) as uow:
            assert (
                await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
            ).status == "booked"
            assert (await uow.session.raw.get_one(Job, ids["job"])).status == "BOOKED"
            orders = await _p14_rows(
                uow.session, select(FundingOrder).where(FundingOrder.id.in_(order_ids))
            )
            assert len(orders) == 2 and all(
                row.status == "CAPTURED" and row.provider_order_id and row.expected_paise == 1000
                for row in orders
            )
            captures = await _p14_rows(
                uow.session,
                select(PaymentCapture).where(PaymentCapture.tranche_id.in_(tranche_ids)),
            )
            assert len(captures) == 2
            capture_ids = {row.tranche_id: row.id for row in captures}
            assert all(
                row.disposition == "APPLIED"
                and row.actual_paise == 1000
                and row.provider_payment_id
                and row.captured_at is not None
                for row in captures
            )
            order_references = {order.id: order.provider_order_id for order in orders}
            assert all(
                row.provider_payment_id == f"pay:{order_references[row.funding_order_id]}"
                for row in captures
            )
            for tranche_id, day_id in zip(tranche_ids, ids["days"], strict=True):
                tranche_row = await uow.session.raw.get_one(EscrowTranche, tranche_id)
                assert (
                    tranche_row.assignment_id == ids["assignment"]
                    and tranche_row.work_day_id == day_id
                )
                assert tranche_row.kind == "day" and tranche_row.amount_paise == 1000
                assert tranche_row.status == "FUNDED" and tranche_row.funded_at is not None
                assert tranche_row.hold_until is not None
                assert await settlement.capacity(
                    uow.session, tranche_id, capture_ids[tranche_id]
                ) == (1000, 0)
            operation = (
                await settlement.release_tranche(
                    uow.session,
                    tranche_id=tranche,
                    worker_amount=1000,
                    reason="restricted runtime",
                    actor=ids["employer"],
                    now=frozen_clock.now(),
                    refund_remainder=False,
                )
            )[0]
            split_release = (
                await settlement.release_tranche(
                    uow.session,
                    tranche_id=split_tranche,
                    worker_amount=700,
                    reason="restricted split release",
                    actor=ids["employer"],
                    now=frozen_clock.now(),
                    refund_remainder=False,
                )
            )[0]
            split_refund = (
                await settlement.refund_tranche(
                    uow.session,
                    tranche_id=split_tranche,
                    amount_paise=300,
                    reason="restricted split refund",
                    actor=ids["employer"],
                    now=frozen_clock.now(),
                )
            )[0]
            assert (split_release.kind, split_release.requested_amount_paise) == ("RELEASE", 700)
            assert (split_refund.kind, split_refund.requested_amount_paise) == ("REFUND", 300)
            assert split_release.capture_id == split_refund.capture_id == capture_ids[split_tranche]
            assert operation.capture_id == capture_ids[tranche]
            assert (
                len(
                    {
                        operation.operation_key,
                        split_release.operation_key,
                        split_refund.operation_key,
                    }
                )
                == 3
            )
            replay = (
                await settlement.refund_tranche(
                    uow.session,
                    tranche_id=split_tranche,
                    amount_paise=300,
                    reason="restricted split refund",
                    actor=ids["employer"],
                    now=frozen_clock.now(),
                )
            )[0]
            assert replay.id == split_refund.id
            assert await settlement.capacity(uow.session, split_tranche) == (1000, 1000)
        operation_ids = [operation.id, split_release.id, split_refund.id]
        await publish(sessions, settings, frozen_clock)
        async with UnitOfWork(sessions) as uow:
            operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
            assert operation.provider_reference is not None
            for operation_id in operation_ids:
                row = await uow.session.raw.get_one(PaymentOperation, operation_id)
                assert row.status == "SUBMITTED" and row.provider_reference and row.attempts == 1
        await event(
            sessions,
            settings,
            frozen_clock,
            kind="release.allocated",
            event_id=f"restricted-allocation:{operation.id}",
            operation_key=operation.operation_key,
            provider_reference=operation.provider_reference,
            amount_paise=1000,
        )
        await publish(sessions, settings, frozen_clock)
        async with UnitOfWork(sessions) as uow:
            operation = await uow.session.raw.get_one(PaymentOperation, operation.id)
            assert operation.status == "SUBMITTED"
            assert (
                await uow.session.raw.get_one(EscrowTranche, tranche)
            ).released_to_worker_paise == 0
            phases = await _p14_rows(
                uow.session,
                select(LedgerGroup.phase).where(LedgerGroup.operation_id == operation.id),
            )
            assert phases == ["P2"]
        event_ids = [f"restricted-allocation:{operation.id}"]
        event_ids.extend(f"restricted-capture:{tranche_id}" for tranche_id in tranche_ids)
        for operation_id in operation_ids:
            async with UnitOfWork(sessions) as uow:
                row = await uow.session.raw.get_one(PaymentOperation, operation_id)
            event_id = f"restricted-final:{operation_id}"
            event_ids.append(event_id)
            await event(
                sessions,
                settings,
                frozen_clock,
                kind="release.settled" if row.kind == "RELEASE" else "refund.processed",
                event_id=event_id,
                operation_key=row.operation_key,
                provider_reference=row.provider_reference,
                amount_paise=row.requested_amount_paise,
            )
            await publish(sessions, settings, frozen_clock)
        await publish(sessions, settings, frozen_clock)
        async with UnitOfWork(sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"
            assert await uow.session.scalar(text("SELECT session_user")) == "mokama_app"
            tranche_row = await uow.session.raw.get_one(EscrowTranche, tranche)
            assert tranche_row.status == "RELEASED" and tranche_row.released_to_worker_paise == 1000
            assert tranche_row.refunded_to_employer_paise == 0
            split = await uow.session.raw.get_one(EscrowTranche, split_tranche)
            assert split.status == "PARTIALLY_RELEASED"
            assert (split.released_to_worker_paise, split.refunded_to_employer_paise) == (700, 300)
            assert await settlement.capacity(uow.session, tranche) == (1000, 1000)
            assert await settlement.capacity(uow.session, split_tranche) == (1000, 1000)
            for operation_id in operation_ids:
                row = await uow.session.raw.get_one(PaymentOperation, operation_id)
                assert row.status == "CONFIRMED" and row.provider == "mock"
                assert row.confirmed_amount_paise == row.requested_amount_paise
                assert row.confirmed_at is not None and row.provider_reference
                call = (
                    await uow.session.execute(
                        select(ProviderCall).where(
                            ProviderCall.idempotency_ref == row.operation_key
                        )
                    )
                ).scalar_one()
                assert call.status == "succeeded" and call.attempts == 1
                assert call.response["economic_movement_confirmed"] is True
                assert call.response["confirmed_amount_paise"] == row.confirmed_amount_paise
                attempts = await _p14_rows(
                    uow.session,
                    select(PaymentProviderAttempt).where(
                        PaymentProviderAttempt.operation_key == row.operation_key
                    ),
                )
                assert len(attempts) == 1 and attempts[0].provider == "mock"
                assert attempts[0].outcome == "accepted" and attempts[0].attempt_no == 1
                assert attempts[0].provider_reference == row.provider_reference
                assert attempts[0].request["kind"] == row.kind
                assert attempts[0].request["amount_paise"] == row.confirmed_amount_paise
            for order_id in order_ids:
                call = (
                    await uow.session.execute(
                        select(ProviderCall).where(
                            ProviderCall.idempotency_ref == f"checkout:{order_id}"
                        )
                    )
                ).scalar_one()
                assert (
                    call.operation == "create_order"
                    and call.status == "succeeded"
                    and call.attempts == 1
                )
                attempt_row = (
                    await uow.session.execute(
                        select(PaymentProviderAttempt).where(
                            PaymentProviderAttempt.operation_key == call.idempotency_ref
                        )
                    )
                ).scalar_one()
                assert attempt_row.provider == "mock" and attempt_row.outcome == "accepted"
            events = await _p14_rows(
                uow.session,
                select(PaymentEvent).where(PaymentEvent.provider_event_id.in_(event_ids)),
            )
            assert len(events) == 6 and all(
                row.status == "processed" and row.signature_valid and row.fencing_token >= 1
                for row in events
            )
            await _assert_p14_principal_ledger(
                uow.session, tranche, captured=1000, released=1000, refunded=0
            )
            await _assert_p14_principal_ledger(
                uow.session, split_tranche, captured=1000, released=700, refunded=300
            )
            actions = await _p14_rows(
                uow.session,
                select(ScheduledAction).where(
                    ScheduledAction.entity_id.in_([*order_ids, *tranche_ids]),
                    ScheduledAction.action_type.in_(
                        ("TRANCHE_FUNDING_EXPIRE", "HOLD_EXPIRY_WARNING", "TRANCHE_STUCK_CHECK")
                    ),
                ),
            )
            assert {(row.action_type, row.entity_id, row.status) for row in actions} == {
                *(("TRANCHE_FUNDING_EXPIRE", row, "cancelled") for row in order_ids),
                *(("HOLD_EXPIRY_WARNING", row, "pending") for row in tranche_ids),
                *(("TRANCHE_STUCK_CHECK", row, "pending") for row in tranche_ids),
            }
            assert len(actions) == 6
            outbox = await _p14_rows(
                uow.session,
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id.in_(
                        [
                            *order_ids,
                            *tranche_ids,
                            *capture_ids.values(),
                            *operation_ids,
                            *(row.id for row in events),
                        ]
                    ),
                    OutboxEvent.event_type.in_(
                        (
                            "escrow.checkout_requested",
                            "escrow.provider_capture_record",
                            "escrow.settlement_requested",
                            "escrow.provider_settlement_record",
                            "escrow.webhook",
                            "payment.released",
                            "payment.refund_issued",
                        )
                    ),
                ),
            )
            assert {(row.event_type, row.aggregate_id) for row in outbox} >= {
                *(("escrow.checkout_requested", row) for row in order_ids),
                *(("escrow.provider_capture_record", row) for row in capture_ids.values()),
                *(("escrow.settlement_requested", row) for row in operation_ids),
                *(("escrow.provider_settlement_record", row) for row in operation_ids),
                *(("escrow.webhook", row.id) for row in events),
                (("payment.released", operation.id)),
                (("payment.released", split_release.id)),
                (("payment.refund_issued", split_refund.id)),
            }
            assert all(row.status == "processed" and row.published_at is not None for row in outbox)
            outbox_id = next(
                row.id for row in outbox if row.event_type == "escrow.checkout_requested"
            )
            audit = await _p14_rows(
                uow.session,
                select(AuditLog).where(
                    AuditLog.entity_id.in_([*order_ids, *tranche_ids, *operation_ids])
                ),
            )
            assert {(row.action, row.entity_id) for row in audit} >= {
                *(("payment.checkout_created", row) for row in order_ids),
                *(("payment.tranche_transition", row) for row in tranche_ids),
                *(("payment.operation_reserved", row) for row in operation_ids),
            }
            assert all(
                row.actor_id == ids["employer"] and row.actor_type == "user"
                for row in audit
                if row.action == "payment.operation_reserved"
            )
            transitions = {
                (row.before["status"], row.after["status"])
                for row in audit
                if row.action == "payment.tranche_transition"
            }
            assert transitions >= {
                ("PENDING_FUNDING", "FUNDED"),
                ("FUNDED", "RELEASING"),
                ("RELEASING", "RELEASED"),
            }
            assert any(after == "PARTIALLY_RELEASED" for _, after in transitions)
            audit_id = next(row.id for row in audit if row.action == "payment.checkout_created")
            group = (
                await uow.session.execute(
                    select(LedgerGroup).where(
                        LedgerGroup.operation_id == operation.id, LedgerGroup.phase == "P2"
                    )
                )
            ).scalar_one()
            group_id = group.id
            entry_id = await uow.session.scalar(
                select(LedgerEntry.id).where(LedgerEntry.entry_group_id == group_id).limit(1)
            )
            assert entry_id is not None
            assert (
                await uow.session.scalar(
                    text(
                        "SELECT has_column_privilege(current_user, 'payment_events', "
                        "'fencing_token', 'UPDATE')"
                    )
                )
                is True
            )
            assert (
                await uow.session.scalar(
                    text(
                        "SELECT has_table_privilege(current_user, 'payment_provider_attempts', "
                        "'DELETE')"
                    )
                )
                is False
            )
            assert (
                await uow.session.scalar(
                    text(
                        "SELECT has_table_privilege(current_user, 'payment_provider_attempts', "
                        "'UPDATE')"
                    )
                )
                is False
            )
            assert (
                await uow.session.scalar(
                    text("SELECT has_table_privilege(current_user, 'ledger_entries', 'UPDATE')")
                )
                is False
            )
            assert (
                await uow.session.scalar(
                    text("SELECT has_table_privilege(current_user, 'ledger_entries', 'DELETE')")
                )
                is False
            )
            for table, column, allowed in (
                ("funding_orders", "status", True),
                ("funding_orders", "expected_paise", False),
                ("payment_captures", "disposition", True),
                ("payment_captures", "actual_paise", False),
                ("payment_operations", "status", True),
                ("payment_operations", "operation_key", False),
                ("payment_events", "payload", False),
                ("provider_calls", "status", True),
                ("provider_calls", "request", False),
                ("outbox_events", "status", True),
                ("outbox_events", "fencing_token", True),
                ("outbox_events", "event_key", False),
            ):
                assert (
                    await uow.session.scalar(
                        text(
                            "SELECT has_column_privilege(current_user, :table, :column, 'UPDATE')"
                        ),
                        {"table": table, "column": column},
                    )
                    is allowed
                )
            for table in (
                "funding_orders",
                "payment_captures",
                "payment_operations",
                "payment_events",
                "provider_calls",
                "audit_log",
                "outbox_events",
            ):
                assert (
                    await uow.session.scalar(
                        text("SELECT has_table_privilege(current_user, :table, 'DELETE')"),
                        {"table": table},
                    )
                    is False
                )
            assert (
                await uow.session.scalar(
                    text("SELECT has_table_privilege(current_user, 'audit_log', 'UPDATE')")
                )
                is False
            )
        with pytest.raises(ProgrammingError):
            async with UnitOfWork(sessions) as uow:
                await uow.session.execute(
                    text("UPDATE payment_provider_attempts SET outcome='changed'")
                )
        permission_denials = (
            ("UPDATE funding_orders SET expected_paise=1 WHERE id=:id", order_ids[0]),
            ("DELETE FROM funding_orders WHERE id=:id", order_ids[0]),
            ("UPDATE payment_captures SET actual_paise=1 WHERE id=:id", capture_ids[tranche]),
            ("DELETE FROM payment_captures WHERE id=:id", capture_ids[tranche]),
            ("UPDATE payment_operations SET operation_key='x' WHERE id=:id", operation.id),
            ("UPDATE payment_operations SET requested_amount_paise=1 WHERE id=:id", operation.id),
            ("DELETE FROM payment_operations WHERE id=:id", operation.id),
            ("UPDATE payment_events SET payload='{}' WHERE id=:id", events[0].id),
            ("DELETE FROM payment_events WHERE id=:id", events[0].id),
            (
                "UPDATE provider_calls SET request='{}' WHERE idempotency_ref=:id",
                operation.operation_key,
            ),
            ("DELETE FROM provider_calls WHERE idempotency_ref=:id", operation.operation_key),
            (
                "DELETE FROM payment_provider_attempts WHERE operation_key=:id",
                operation.operation_key,
            ),
            ("UPDATE ledger_entries SET amount_paise=1 WHERE id=:id", entry_id),
            ("DELETE FROM ledger_entries WHERE id=:id", entry_id),
            ("UPDATE audit_log SET action='x' WHERE id=:id", audit_id),
            ("DELETE FROM audit_log WHERE id=:id", audit_id),
            ("UPDATE outbox_events SET event_key='x' WHERE id=:id", outbox_id),
            ("DELETE FROM outbox_events WHERE id=:id", outbox_id),
        )
        trigger_denials = (
            (
                "UPDATE ledger_groups SET reason='x' WHERE id=:id",
                group_id,
                "posted ledger groups are immutable",
            ),
            ("DELETE FROM ledger_groups WHERE id=:id", group_id, "ledger groups cannot be deleted"),
            (
                "UPDATE escrow_tranches SET amount_paise=1 WHERE id=:id",
                tranche,
                "escrow tranche agreed terms are immutable",
            ),
            (
                "DELETE FROM escrow_tranches WHERE id=:id",
                tranche,
                "escrow tranche records cannot be deleted",
            ),
        )
        for statement, row_id, message, sqlstate in (
            *(
                (statement, row_id, "permission denied", "42501")
                for statement, row_id in permission_denials
            ),
            *(
                (statement, row_id, message, "55000")
                for statement, row_id, message in trigger_denials
            ),
        ):
            with pytest.raises(DBAPIError, match=message) as denied:
                async with UnitOfWork(sessions) as uow:
                    await uow.session.execute(text(statement), {"id": row_id})
            assert getattr(denied.value.orig, "sqlstate", None) == sqlstate
        assert provider_for(settings, frozen_clock).logical_effects == baseline + 3
    finally:
        await runtime.dispose()
        await owner.dispose()


@pytest.mark.parametrize("boundary", ["order", "booking"])
async def test_capture_at_expiry_refunds_even_if_signed_capture_precedes_the_boundary(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    boundary: str,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        deadline = assignment.booking_deadline
    if boundary == "booking":
        frozen_clock.advance(seconds=1800)
        async with UnitOfWork(sessionmaker) as uow:
            await handlers.order_expire(
                handler_context(
                    uow.session,
                    frozen_clock,
                    "TRANCHE_FUNDING_EXPIRE",
                    uuid.UUID(initial["orders"][0]["order_id"]),
                )
            )
        frozen_clock.set(deadline - dt.timedelta(seconds=60))
        await ready(sessionmaker, settings, frozen_clock, ids)
    else:
        async with UnitOfWork(sessionmaker) as uow:
            order = await uow.session.raw.get_one(
                FundingOrder, uuid.UUID(initial["orders"][0]["order_id"])
            )
            deadline = order.expires_at
    frozen_clock.set(deadline)
    await capture(
        sessionmaker,
        settings,
        frozen_clock,
        ids,
        tranche,
        1000,
        occurred=deadline - dt.timedelta(seconds=1),
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        row = (
            await uow.session.execute(
                select(PaymentCapture).where(PaymentCapture.tranche_id == tranche)
            )
        ).scalar_one()
        assert row.disposition == "LATE_REFUND_REQUIRED"
        operation = (
            await uow.session.execute(
                select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
            )
        ).scalar_one()
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        assert operation.kind == "REFUND" and operation.requested_amount_paise == 1000
        assert assignment.status == "accepted_awaiting_funding"


@pytest.mark.parametrize("first", ["capture", "expiry"])
async def test_funding_expiry_and_capture_race_are_serialized_in_postgres(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    first: str,
) -> None:
    from app.db.models.payments import PaymentEvent

    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        deadline = assignment.booking_deadline
    frozen_clock.advance(seconds=1800)
    async with UnitOfWork(sessionmaker) as uow:
        await handlers.order_expire(
            handler_context(
                uow.session,
                frozen_clock,
                "TRANCHE_FUNDING_EXPIRE",
                uuid.UUID(initial["orders"][0]["order_id"]),
            )
        )
    frozen_clock.set(deadline - dt.timedelta(seconds=60))
    replacement = await ready(sessionmaker, settings, frozen_clock, ids)
    async with UnitOfWork(sessionmaker) as uow:
        order = await uow.session.raw.get_one(
            FundingOrder, uuid.UUID(replacement["orders"][0]["order_id"])
        )
        reference = order.provider_order_id
    assert reference is not None
    frozen_clock.set(deadline - dt.timedelta(seconds=1))
    # The capture is signed before the deadline and durably received, but not
    # processed until the independent contender is scheduled.
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="payment.captured",
        event_id="race-capture",
        order_id=reference,
        payment_id=f"pay:{reference}",
        provider_account_id=f"account:{ids['worker']}",
        amount_paise=1000,
        currency="INR",
        occurred_at=(deadline - dt.timedelta(seconds=1)).isoformat(),
    )
    async with UnitOfWork(sessionmaker) as uow:
        payment_event = (
            await uow.session.execute(
                select(PaymentEvent).where(PaymentEvent.provider_event_id == "race-capture")
            )
        ).scalar_one()
        event_id = payment_event.id
    held, release = asyncio.Event(), asyncio.Event()
    holder_pid = 0

    async def holder() -> None:
        nonlocal holder_pid
        async with UnitOfWork(sessionmaker) as uow:
            holder_pid = int(await uow.session.scalar(text("SELECT pg_backend_pid()")))
            locked = await uow.session.scalar(
                select(BookingAssignment)
                .where(BookingAssignment.id == ids["assignment"])
                .with_for_update()
            )
            assert locked is not None and locked.id == ids["assignment"]
            held.set()
            await release.wait()

    async def waiters(count: int) -> None:
        async with asyncio.timeout(5):
            while True:
                for task in tasks.values():
                    if task.done():
                        result = await task
                        raise AssertionError(f"contender finished before holder release: {result}")
                async with UnitOfWork(sessionmaker) as uow:
                    observed = int(
                        await uow.session.scalar(
                            text(
                                "WITH RECURSIVE waiting(pid) AS ("
                                "SELECT pid FROM pg_stat_activity WHERE datname=current_database() "
                                "AND :holder = ANY(pg_blocking_pids(pid)) UNION "
                                "SELECT activity.pid FROM pg_stat_activity AS activity "
                                "JOIN waiting ON waiting.pid = ANY(pg_blocking_pids(activity.pid)) "
                                "WHERE activity.datname=current_database()) "
                                "SELECT count(*) FROM waiting"
                            ),
                            {"holder": holder_pid},
                        )
                        or 0
                    )
                if observed >= count:
                    return
                await asyncio.sleep(0.01)

    async def capture_task() -> str:
        async with UnitOfWork(sessionmaker) as uow:
            row = await uow.session.raw.get_one(PaymentEvent, event_id)
            result = await funding.capture(
                uow.session,
                row,
                now=deadline - dt.timedelta(seconds=1) if first == "capture" else deadline,
            )
        return result

    async def expiry_task() -> HandlerResult:
        async with UnitOfWork(sessionmaker) as uow:
            result = await handlers.funding_window_expire(
                handler_context(
                    uow.session,
                    SimpleNamespace(now=lambda: deadline),
                    "FUNDING_WINDOW_EXPIRE",
                    ids["assignment"],
                )
            )
        return result

    holder_task = asyncio.create_task(holder())
    await held.wait()
    tasks: dict[str, asyncio.Task[Any]] = {}
    try:
        tasks[first] = asyncio.create_task(capture_task() if first == "capture" else expiry_task())
        await waiters(1)
        second = "expiry" if first == "capture" else "capture"
        tasks[second] = asyncio.create_task(
            capture_task() if second == "capture" else expiry_task()
        )
        await waiters(2)
    finally:
        release.set()
        await holder_task
        await asyncio.gather(*tasks.values(), return_exceptions=True)
    capture_result = await tasks["capture"]
    expiry_result = await tasks["expiry"]
    assert capture_result == ("APPLIED" if first == "capture" else "LATE_REFUND_REQUIRED")
    assert expiry_result.noop is (first == "capture")
    frozen_clock.set(deadline)
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        assert assignment.status == ("booked" if first == "capture" else "expired")
        if first == "expiry":
            assert (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == tranche)
                )
            ).scalar_one().kind == "REFUND"


async def test_release_allocation_posts_p2_but_only_settlement_posts_p3_and_notifies(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    ids = await booking(sessionmaker, frozen_clock, wage=1000)
    initial = await ready(sessionmaker, settings, frozen_clock, ids)
    tranche = uuid.UUID(initial["orders"][0]["tranche_id"])
    await capture(sessionmaker, settings, frozen_clock, ids, tranche, 1000)
    async with UnitOfWork(sessionmaker) as uow:
        operation = (
            await settlement.release_tranche(
                uow.session,
                tranche_id=tranche,
                worker_amount=1000,
                reason="two-phases",
                actor=ids["employer"],
                now=frozen_clock.now(),
                refund_remainder=False,
            )
        )[0]
        operation_id = operation.id
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        assert operation.provider_reference
        reference, key = operation.provider_reference, operation.operation_key
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.allocated",
        event_id="allocation",
        operation_key=key,
        provider_reference=reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert operation.status == "SUBMITTED" and row.released_to_worker_paise == 0
        phases = (
            (
                await uow.session.execute(
                    select(LedgerGroup.phase).where(LedgerGroup.operation_id == operation_id)
                )
            )
            .scalars()
            .all()
        )
        assert phases == ["P2"]
        assert not await uow.session.scalar(
            select(Notification.id).where(Notification.notification_type == "payment_released")
        )
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        event_id="settlement",
        operation_key=key,
        provider_reference=reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    await event(
        sessionmaker,
        settings,
        frozen_clock,
        kind="release.settled",
        event_id="settlement",
        operation_key=key,
        provider_reference=reference,
        amount_paise=1000,
    )
    await publish(sessionmaker, settings, frozen_clock)
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.raw.get_one(PaymentOperation, operation_id)
        row = await uow.session.raw.get_one(EscrowTranche, tranche)
        assert operation.status == "CONFIRMED" and row.released_to_worker_paise == 1000
        phases = (
            (
                await uow.session.execute(
                    select(LedgerGroup.phase).where(LedgerGroup.operation_id == operation_id)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(phases) == ["P2", "P3"]
        assert await uow.session.scalar(
            select(Notification.id).where(Notification.notification_type == "payment_released")
        )
