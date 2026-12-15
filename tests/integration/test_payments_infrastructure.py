"""Prompt 13 PostgreSQL evidence for inbox integrity and RECORD_ONLY lifecycle."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any, cast

import pytest
import redis.asyncio as redis_asyncio
from app.core.config import AppEnv, Settings
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    ExternalPaymentDeclaration,
    ExternalPaymentRecord,
    LedgerGroup,
    PaymentEvent,
    PaymentOperation,
    ProviderCall,
)
from app.db.models.trust_ops import AuditLog, Notification, OutboxEvent, ScheduledAction
from app.db.models.work import WorkDay
from app.modules.payments.operations import submit_synthetic_operation
from app.modules.payments.providers.mock import SyntheticMockProvider
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.payments.service import (
    declare_external_payment,
    receive_webhook,
    respond_external_payment,
    webhook_signature,
)
from app.modules.scheduler import repository as scheduler_repository
from app.modules.scheduler.handlers import production_registry
from app.workers.outbox_publisher import OutboxPublisher
from app.workers.scheduler_loop import SchedulerEngine
from pydantic import SecretStr
from sqlalchemy import event, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from tests.integration.test_honour_engine import add_assignment, add_user, add_workday
from tests.integration.test_honour_merge_gate import _runtime_engine
from tests.integration.test_payments_operations import (
    _escrow_capture,
    _wait_for_assignment_lock_waiters,
)

pytestmark = pytest.mark.integration


class _Redis:
    async def set(self, *_args: Any, **_kwargs: Any) -> bool:
        return True


async def test_verified_webhook_inbox_dedupes_and_records_conflicting_identity(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    settings = Settings(
        app_env=AppEnv.TEST,
        payment_webhook_secret=SecretStr("synthetic-webhook-secret-only"),
    )
    timestamp = str(int(frozen_clock.now().timestamp()))
    original = b'{"event_id":"evt-13-1","event_type":"capture.pending","currency":"INR"}'
    assert settings.payment_webhook_secret is not None
    secret = settings.payment_webhook_secret.get_secret_value()
    signature = webhook_signature(
        secret,
        timestamp=timestamp,
        environment="test",
        body=original,
    )
    first, replay = await asyncio.gather(
        receive_webhook(
            sessionmaker,
            settings=settings,
            clock=frozen_clock,
            timestamp=timestamp,
            signature=signature,
            body=original,
        ),
        receive_webhook(
            sessionmaker,
            settings=settings,
            clock=frozen_clock,
            timestamp=timestamp,
            signature=signature,
            body=original,
        ),
    )
    conflict_body = b'{"event_id":"evt-13-1","event_type":"capture.settled","currency":"INR"}'
    conflict_signature = webhook_signature(
        secret,
        timestamp=timestamp,
        environment="test",
        body=conflict_body,
    )
    conflict = await receive_webhook(
        sessionmaker,
        settings=settings,
        clock=frozen_clock,
        timestamp=timestamp,
        signature=conflict_signature,
        body=conflict_body,
    )
    assert {first["duplicate"], replay["duplicate"]} == {False, True}
    assert first["accepted"] and replay["accepted"]
    assert conflict["conflict"] is True

    with pytest.raises(Forbidden):
        await receive_webhook(
            sessionmaker,
            settings=settings,
            clock=frozen_clock,
            timestamp=timestamp,
            signature="0" * 64,
            body=original,
        )
    async with UnitOfWork(sessionmaker) as uow:
        events = (await uow.session.execute(select(PaymentEvent))).scalars().all()
        audits = (await uow.session.execute(select(AuditLog))).scalars().all()
        assert len(events) == 1
        assert events[0].status == "received"
        assert events[0].signature_valid is True
        assert events[0].payload["body_fingerprint"]
        assert len(audits) == 1
        assert audits[0].action == "payment.webhook_identity_conflict"


async def test_record_only_declaration_partial_confirmation_and_fenced_expiry(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Settings
) -> None:
    now = frozen_clock.now()
    employer, worker, job_id, assignment_id, day_id = (uuid.uuid4() for _ in range(5))
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker,
        employer_id=employer,
        accepted_at=now - dt.timedelta(hours=3),
        payment_mode="RECORD_ONLY",
        status="booked",
    )
    await add_workday(
        sessionmaker,
        day_id=day_id,
        assignment_id=assignment_id,
        job_id=job_id,
        start=now - dt.timedelta(hours=6),
        end=now - dt.timedelta(hours=1),
    )
    async with UnitOfWork(sessionmaker) as uow:
        unit = await uow.session.scalar(
            select(WorkDay).where(WorkDay.id == day_id).with_for_update()
        )
        assert unit is not None
        unit.status = "APPROVED"
        unit.payment_state = "DUE"
        unit.approved_at = now
        unit.approved_by = "employer"
        unit.work_finished_at = now

    async with UnitOfWork(sessionmaker) as uow:
        first = await declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=day_id,
            unit_type="work_day",
            body=ExternalDeclarationCreate(amount_paise=2500, method="CASH"),
            now=now,
        )
    first_id = uuid.UUID(str(first["id"]))
    assert first["status"] == "PENDING"
    assert first["expires_at"] == (now + dt.timedelta(hours=24))

    async with UnitOfWork(sessionmaker) as uow:
        confirmed = await respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=first_id,
            decision="confirm",
            now=now + dt.timedelta(minutes=1),
        )
    assert confirmed["status"] == "CONFIRMED"
    with pytest.raises(Conflict):
        async with UnitOfWork(sessionmaker) as uow:
            await respond_external_payment(
                uow.session,
                actor_id=worker,
                declaration_id=first_id,
                decision="confirm",
                now=now + dt.timedelta(minutes=2),
            )

    async with UnitOfWork(sessionmaker) as uow:
        record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        assert (record.agreed_due_paise, record.confirmed_total_paise, record.balance_paise) == (
            10_000,
            2_500,
            7_500,
        )
        assert record.state == "PARTIALLY_PAID"
        expiry_action = (
            await uow.session.execute(
                select(ScheduledAction).where(ScheduledAction.entity_id == first_id)
            )
        ).scalar_one()
        assert expiry_action.status == "cancelled"

    async with UnitOfWork(sessionmaker) as uow:
        second = await declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=day_id,
            unit_type="work_day",
            body=ExternalDeclarationCreate(
                amount_paise=7500, method="EXTERNAL_UPI", masked_reference="****23"
            ),
            now=now + dt.timedelta(minutes=3),
        )
    second_id = uuid.UUID(str(second["id"]))
    frozen_clock.advance(days=1, seconds=3 * 60)
    with pytest.raises(Conflict) as late_response:
        async with UnitOfWork(sessionmaker) as uow:
            await respond_external_payment(
                uow.session,
                actor_id=worker,
                declaration_id=second_id,
                decision="confirm",
                now=frozen_clock.now(),
            )
    assert late_response.value.details["reason"] == "declaration_not_respondable"

    engine = SchedulerEngine(
        sessionmaker,
        test_settings,
        frozen_clock,
        cast(Any, _Redis()),
        production_registry(),
    )
    async with UnitOfWork(sessionmaker) as uow:
        due_actions = await scheduler_repository.claim_due(
            uow.session,
            now=frozen_clock.now(),
            limit=20,
            max_attempts=test_settings.scheduler_max_attempts,
            lease_seconds=test_settings.scheduler_lease_seconds,
        )
        expiry_action = next(
            row
            for row in due_actions
            if row.action_type == "EXTERNAL_DECLARATION_EXPIRE" and row.entity_id == second_id
        )
        stale_claim = engine._claim_of(expiry_action)

    # Simulate a newer claimant having fenced the old worker out.
    async with UnitOfWork(sessionmaker) as uow:
        current_action = await uow.session.scalar(
            select(ScheduledAction)
            .where(ScheduledAction.id == stale_claim.action_id)
            .with_for_update()
        )
        assert current_action is not None
        current_action.lease_token = uuid.uuid4()
        current_action.fencing_token += 1
        current_action.lease_expires_at = frozen_clock.now() + dt.timedelta(
            seconds=test_settings.scheduler_lease_seconds
        )

    await engine._execute(expiry_action)
    async with UnitOfWork(sessionmaker) as uow:
        still_pending = await uow.session.scalar(
            select(ExternalPaymentDeclaration).where(ExternalPaymentDeclaration.id == second_id)
        )
        assert still_pending is not None and still_pending.status == "PENDING"
        assert not await uow.session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "external_payment.expired")
        )
        action = await uow.session.scalar(
            select(ScheduledAction).where(ScheduledAction.id == stale_claim.action_id)
        )
        assert action is not None
        current_action = action

    # The currently fenced token runs the registered Mode A handler. Inject a
    # commit failure after the handler has staged expiry and outbox effects;
    # the transaction must roll all business effects back together.
    def fail_expiry_commit(session: Session, _flush_context: Any, _instances: Any) -> None:
        if any(
            isinstance(row, ExternalPaymentDeclaration) and row.status == "EXPIRED"
            for row in session.dirty
        ):
            raise RuntimeError("synthetic expiry persistence failure")

    event.listen(Session, "before_flush", fail_expiry_commit)
    try:
        await engine._execute(current_action)
    finally:
        event.remove(Session, "before_flush", fail_expiry_commit)
    async with UnitOfWork(sessionmaker) as uow:
        rolled_back = await uow.session.scalar(
            select(ExternalPaymentDeclaration).where(ExternalPaymentDeclaration.id == second_id)
        )
        assert rolled_back is not None and rolled_back.status == "PENDING"
        assert not await uow.session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "external_payment.expired")
        )
        unchanged_record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        assert (unchanged_record.confirmed_total_paise, unchanged_record.balance_paise) == (
            2_500,
            7_500,
        )

    # The retryable action is scheduled on the existing bounded retry policy;
    # advance the frozen test clock to that actual due time, then replay it.
    frozen_clock.advance(seconds=30)
    stats = await engine.tick()
    assert stats["executed"] >= 1

    async with UnitOfWork(sessionmaker) as uow:
        second_row = await uow.session.scalar(
            select(ExternalPaymentDeclaration).where(ExternalPaymentDeclaration.id == second_id)
        )
        record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        expiry_outbox = (
            (
                await uow.session.execute(
                    select(OutboxEvent).where(OutboxEvent.event_type == "external_payment.expired")
                )
            )
            .scalars()
            .all()
        )
        assert second_row is not None and second_row.status == "EXPIRED"
        assert (record.confirmed_total_paise, record.balance_paise, record.state) == (
            2_500,
            7_500,
            "PARTIALLY_PAID",
        )
        assert {item.payload["user_id"] for item in expiry_outbox} == {str(employer), str(worker)}

    contest_now = now + dt.timedelta(days=1, minutes=4)
    async with UnitOfWork(sessionmaker) as uow:
        third = await declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=day_id,
            unit_type="work_day",
            body=ExternalDeclarationCreate(amount_paise=1_000, method="CASH"),
            now=contest_now,
        )
    async with UnitOfWork(sessionmaker) as uow:
        contested = await respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=uuid.UUID(str(third["id"])),
            decision="contest",
            now=contest_now + dt.timedelta(minutes=1),
        )
    assert contested["status"] == "CONTESTED"
    async with UnitOfWork(sessionmaker) as uow:
        record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        assert (record.confirmed_total_paise, record.balance_paise, record.state) == (
            2_500,
            7_500,
            "CONTESTED",
        )
    with pytest.raises(Conflict) as contested_record:
        async with UnitOfWork(sessionmaker) as uow:
            await declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=day_id,
                unit_type="work_day",
                body=ExternalDeclarationCreate(amount_paise=1_000, method="CASH"),
                now=contest_now + dt.timedelta(minutes=2),
            )
    assert contested_record.value.details["reason"] == "external_payment_record_contested"


@pytest.mark.parametrize(
    "decision_pair",
    [("confirm", "confirm"), ("confirm", "contest")],
)
async def test_external_declaration_races_serialize_creation_and_counterparty_decision(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    decision_pair: tuple[str, str],
) -> None:
    now = frozen_clock.now()
    employer, worker, job_id, assignment_id, day_id = (uuid.uuid4() for _ in range(5))
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker,
        employer_id=employer,
        accepted_at=now - dt.timedelta(hours=3),
        payment_mode="RECORD_ONLY",
        status="booked",
    )
    await add_workday(
        sessionmaker,
        day_id=day_id,
        assignment_id=assignment_id,
        job_id=job_id,
        start=now - dt.timedelta(hours=6),
        end=now - dt.timedelta(hours=1),
    )
    async with UnitOfWork(sessionmaker) as uow:
        unit = await uow.session.scalar(
            select(WorkDay).where(WorkDay.id == day_id).with_for_update()
        )
        assert unit is not None
        unit.status = "APPROVED"
        unit.payment_state = "DUE"
        unit.approved_at = now
        unit.approved_by = "employer"
        unit.work_finished_at = now

    async def create_declaration() -> dict[str, Any]:
        async with UnitOfWork(sessionmaker) as uow:
            created = await declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=day_id,
                unit_type="work_day",
                body=ExternalDeclarationCreate(amount_paise=2_500, method="CASH"),
                now=now,
            )
        return created

    create_lock_acquired = asyncio.Event()
    release_create_lock = asyncio.Event()

    async def hold_assignment_for_creation() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.scalar(
                select(BookingAssignment)
                .where(BookingAssignment.id == assignment_id)
                .with_for_update()
            )
            create_lock_acquired.set()
            await release_create_lock.wait()

    create_holder = asyncio.create_task(hold_assignment_for_creation())
    await create_lock_acquired.wait()
    create_tasks = [
        asyncio.create_task(create_declaration()),
        asyncio.create_task(create_declaration()),
    ]
    try:
        await _wait_for_assignment_lock_waiters(sessionmaker, 2)
    finally:
        release_create_lock.set()
        await create_holder
    declarations = await asyncio.gather(*create_tasks, return_exceptions=True)
    created = [item for item in declarations if isinstance(item, dict)]
    rejected = [item for item in declarations if isinstance(item, Conflict)]
    assert len(created) == len(rejected) == 1
    declaration_id = uuid.UUID(str(created[0]["id"]))
    async with UnitOfWork(sessionmaker) as uow:
        rows = (await uow.session.execute(select(ExternalPaymentDeclaration))).scalars().all()
        assert len(rows) == 1 and rows[0].status == "PENDING"
        assert rows[0].amount_paise == 2_500
        record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        assert (record.confirmed_total_paise, record.balance_paise, record.state) == (
            0,
            10_000,
            "OUTSTANDING",
        )

    with pytest.raises(Forbidden):
        async with UnitOfWork(sessionmaker) as uow:
            await respond_external_payment(
                uow.session,
                actor_id=employer,
                declaration_id=declaration_id,
                decision="confirm",
                now=now + dt.timedelta(minutes=1),
            )

    async def decide(decision: str) -> Any:
        try:
            async with UnitOfWork(sessionmaker) as uow:
                return await respond_external_payment(
                    uow.session,
                    actor_id=worker,
                    declaration_id=declaration_id,
                    decision=decision,
                    now=now + dt.timedelta(minutes=2),
                )
        except Conflict as exc:
            return exc

    decision_lock_acquired = asyncio.Event()
    release_decision_lock = asyncio.Event()

    async def hold_assignment_for_decision() -> None:
        async with UnitOfWork(sessionmaker) as uow:
            await uow.session.scalar(
                select(BookingAssignment)
                .where(BookingAssignment.id == assignment_id)
                .with_for_update()
            )
            decision_lock_acquired.set()
            await release_decision_lock.wait()

    decision_holder = asyncio.create_task(hold_assignment_for_decision())
    await decision_lock_acquired.wait()
    decision_tasks = [asyncio.create_task(decide(value)) for value in decision_pair]
    try:
        await _wait_for_assignment_lock_waiters(sessionmaker, 2)
    finally:
        release_decision_lock.set()
        await decision_holder
    decisions = await asyncio.gather(*decision_tasks)
    winners = [item for item in decisions if isinstance(item, dict)]
    losers = [item for item in decisions if isinstance(item, Conflict)]
    assert len(winners) == len(losers) == 1
    async with UnitOfWork(sessionmaker) as uow:
        declaration = await uow.session.scalar(
            select(ExternalPaymentDeclaration).where(
                ExternalPaymentDeclaration.id == declaration_id
            )
        )
        record = (await uow.session.execute(select(ExternalPaymentRecord))).scalar_one()
        assert declaration is not None and declaration.status in {"CONFIRMED", "CONTESTED"}
        if declaration.status == "CONFIRMED":
            assert (record.confirmed_total_paise, record.balance_paise, record.state) == (
                2_500,
                7_500,
                "PARTIALLY_PAID",
            )
        else:
            assert (record.confirmed_total_paise, record.balance_paise, record.state) == (
                0,
                10_000,
                "CONTESTED",
            )
        assert not await uow.session.scalar(select(LedgerGroup.id))


async def test_restricted_runtime_executes_synthetic_and_record_only_payment_lifecycle(
    sessionmaker: Any,
    truncate_tables: None,
    test_database_url: str,
    test_settings: Settings,
    frozen_clock: Any,
    test_redis_url: str,
) -> None:
    now = frozen_clock.now()
    employer, worker, job_id, assignment_id, day_id = (uuid.uuid4() for _ in range(5))
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker,
        employer_id=employer,
        accepted_at=now - dt.timedelta(hours=3),
        payment_mode="RECORD_ONLY",
        status="booked",
    )
    await add_workday(
        sessionmaker,
        day_id=day_id,
        assignment_id=assignment_id,
        job_id=job_id,
        start=now - dt.timedelta(hours=6),
        end=now - dt.timedelta(hours=1),
    )
    async with UnitOfWork(sessionmaker) as uow:
        workday = await uow.session.scalar(
            select(WorkDay).where(WorkDay.id == day_id).with_for_update()
        )
        assert workday is not None
        workday.status = "APPROVED"
        workday.payment_state = "DUE"
        workday.approved_at = now
        workday.approved_by = "employer"
        workday.work_finished_at = now
    escrow_ids = await _escrow_capture(sessionmaker, now)
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    runtime_sessions = async_sessionmaker(runtime_engine, expire_on_commit=False, autoflush=False)
    redis_client = redis_asyncio.Redis.from_url(test_redis_url, decode_responses=True)
    try:
        runtime_settings = test_settings.model_copy(
            update={"payment_webhook_secret": SecretStr("runtime-synthetic-webhook-secret")}
        )
        provider_result = await submit_synthetic_operation(
            runtime_sessions,
            settings=runtime_settings,
            provider=SyntheticMockProvider(),
            assignment_id=escrow_ids["assignment"],
            tranche_id=escrow_ids["tranche"],
            capture_id=escrow_ids["capture"],
            kind="RELEASE",
            amount_paise=2_000,
            occurrence_key="restricted-runtime-lifecycle",
        )
        assert provider_result["status"] == "SUBMITTED"
        assert provider_result["movement_confirmed"] is False

        webhook_body = b'{"event_id":"restricted-runtime-event","event_type":"mock.notice"}'
        assert runtime_settings.payment_webhook_secret is not None
        timestamp = str(int(now.timestamp()))
        signature = webhook_signature(
            runtime_settings.payment_webhook_secret.get_secret_value(),
            timestamp=timestamp,
            environment="test",
            body=webhook_body,
        )
        webhook_result = await receive_webhook(
            runtime_sessions,
            settings=runtime_settings,
            clock=frozen_clock,
            timestamp=timestamp,
            signature=signature,
            body=webhook_body,
        )
        assert webhook_result == {"accepted": True, "duplicate": False}

        async with UnitOfWork(runtime_sessions) as uow:
            declaration = await declare_external_payment(
                uow.session,
                actor_id=employer,
                unit_id=day_id,
                unit_type="work_day",
                body=ExternalDeclarationCreate(amount_paise=2_500, method="CASH"),
                now=now,
            )
        async with UnitOfWork(runtime_sessions) as uow:
            confirmation = await respond_external_payment(
                uow.session,
                actor_id=worker,
                declaration_id=uuid.UUID(str(declaration["id"])),
                decision="confirm",
                now=now + dt.timedelta(minutes=1),
            )
        assert confirmation["status"] == "CONFIRMED"

        async with UnitOfWork(runtime_sessions) as uow:
            current_user = await uow.session.scalar(text("SELECT current_user"))
            operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
            calls = (await uow.session.execute(select(ProviderCall))).scalars().all()
            event_rows = (await uow.session.execute(select(PaymentEvent))).scalars().all()
            records = (await uow.session.execute(select(ExternalPaymentRecord))).scalars().all()
            assert current_user == "mokama_app"
            assert len(operations) == len(calls) == 1
            assert operations[0].status == "SUBMITTED"
            assert calls[0].status == "succeeded"
            assert len(event_rows) == 1 and event_rows[0].status == "received"
            assert len(records) == 1
            assert (records[0].confirmed_total_paise, records[0].balance_paise) == (
                2_500,
                7_500,
            )
            assert not await uow.session.scalar(select(LedgerGroup.id))

        publisher = OutboxPublisher(runtime_sessions, runtime_settings, frozen_clock, redis_client)
        published = await publisher.run_once(batch_size=10)
        assert published == {"claimed": 2, "processed": 2, "failed": 0}
        async with UnitOfWork(runtime_sessions) as uow:
            notices = (await uow.session.execute(select(Notification))).scalars().all()
            assert len(notices) == 2
            assert all(notice.notification_type == "external_payment_update" for notice in notices)
    finally:
        await redis_client.aclose()
        await owner_engine.dispose()
        await runtime_engine.dispose()


async def test_payment_runtime_grants_are_column_scoped_and_delete_free(
    test_database_url: str, truncate_tables: None
) -> None:
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        async with runtime_engine.begin() as connection:
            assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
            for table in (
                "payment_accounts",
                "funding_orders",
                "payment_captures",
                "payment_operations",
                "payment_events",
                "provider_calls",
                "external_payment_records",
                "external_payment_declarations",
            ):
                assert not await connection.scalar(
                    text(f"SELECT has_table_privilege('mokama_app', 'public.{table}', 'DELETE')")
                )
                assert not await connection.scalar(
                    text(f"SELECT has_table_privilege('mokama_app', 'public.{table}', 'TRUNCATE')")
                )
            for table in ("payment_operations", "payment_events", "provider_calls"):
                assert not await connection.scalar(
                    text(f"SELECT has_table_privilege('mokama_app', 'public.{table}', 'UPDATE')")
                )
            writable = set(
                (
                    await connection.execute(
                        text(
                            "SELECT table_name, column_name FROM information_schema."
                            "column_privileges "
                            "WHERE grantee='mokama_app' AND privilege_type='UPDATE' "
                            "AND table_name IN "
                            "('payment_accounts','funding_orders','payment_captures','payment_operations',"
                            "'payment_events','provider_calls','external_payment_records',"
                            "'external_payment_declarations')"
                        )
                    )
                ).all()
            )
            assert ("payment_operations", "operation_key") not in writable
            assert ("payment_events", "payload") not in writable
            assert ("provider_calls", "request") not in writable
            assert ("external_payment_declarations", "amount_paise") not in writable
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("UPDATE payment_operations SET operation_key=operation_key")
                    )
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with connection.begin_nested():
                    await connection.execute(text("DELETE FROM provider_calls"))
    finally:
        await owner_engine.dispose()
        await runtime_engine.dispose()
