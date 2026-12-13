"""Prompt 13 PostgreSQL evidence for inbox integrity and RECORD_ONLY lifecycle."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any, cast

import pytest
from app.core.config import AppEnv, Settings
from app.core.errors import Conflict, Forbidden
from app.core.uow import UnitOfWork
from app.db.models.payments import (
    ExternalPaymentDeclaration,
    ExternalPaymentRecord,
    PaymentEvent,
)
from app.db.models.trust_ops import AuditLog, OutboxEvent, ScheduledAction
from app.db.models.work import WorkDay
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.payments.service import (
    declare_external_payment,
    receive_webhook,
    respond_external_payment,
    webhook_signature,
)
from app.modules.scheduler.handlers import production_registry
from app.workers.scheduler_loop import SchedulerEngine
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from tests.integration.test_honour_engine import add_assignment, add_user, add_workday
from tests.integration.test_honour_merge_gate import _runtime_engine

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
    engine = SchedulerEngine(
        sessionmaker,
        test_settings,
        frozen_clock,
        cast(Any, _Redis()),
        production_registry(),
    )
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
