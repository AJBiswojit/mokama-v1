"""Durable synthetic operation intents, reservations and immutable provenance."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.config import AppEnv
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    EscrowTranche,
    FundingOrder,
    LedgerGroup,
    PaymentAccount,
    PaymentCapture,
    PaymentOperation,
    ProviderCall,
)
from app.modules.payments.ledger import ConfirmedEvidence, PostingKind, post_confirmed_group
from app.modules.payments.operations import _stable_operation_key, submit_synthetic_operation
from app.modules.payments.providers.mock import SyntheticMockProvider
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tests.integration.test_honour_engine import add_assignment, add_user, add_workday

pytestmark = pytest.mark.integration


async def _escrow_capture(
    sessionmaker: Any, now: dt.datetime, capture_paise: int = 10_000
) -> dict[str, uuid.UUID]:
    employer, worker, job_id, assignment_id, day_id, tranche_id, order_id, capture_id = (
        uuid.uuid4() for _ in range(8)
    )
    await add_user(sessionmaker, employer, roles=("employer",))
    await add_user(sessionmaker, worker, roles=("worker",))
    await add_assignment(
        sessionmaker,
        assignment_id=assignment_id,
        job_id=job_id,
        worker_id=worker,
        employer_id=employer,
        accepted_at=now - dt.timedelta(hours=1),
        payment_mode="ESCROW",
        status="booked",
    )
    await add_workday(
        sessionmaker,
        day_id=day_id,
        assignment_id=assignment_id,
        job_id=job_id,
        start=now - dt.timedelta(hours=2),
        end=now - dt.timedelta(hours=1),
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            EscrowTranche(
                id=tranche_id,
                assignment_id=assignment_id,
                payment_mode="ESCROW",
                work_day_id=day_id,
                session_id=None,
                kind="day",
                amount_paise=capture_paise,
                platform_fee_paise=0,
                gateway_fee_paise=0,
                status="FUNDED",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            FundingOrder(
                id=order_id,
                tranche_id=tranche_id,
                assignment_id=assignment_id,
                provider="mock",
                provider_order_id=f"order-{order_id}",
                attempt_no=1,
                expected_paise=capture_paise,
                currency="INR",
                expires_at=now + dt.timedelta(hours=1),
                status="CAPTURED",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            PaymentCapture(
                id=capture_id,
                funding_order_id=order_id,
                tranche_id=tranche_id,
                assignment_id=assignment_id,
                provider="mock",
                provider_payment_id=f"pay-{capture_id}",
                actual_paise=capture_paise,
                currency="INR",
                captured_at=now,
                disposition="APPLIED",
                provider_payload_hash="a" * 64,
            )
        )
        uow.session.raw.add(
            PaymentAccount(
                user_id=worker,
                provider="mock",
                provider_account_id=f"account-{worker}",
                payout_type="upi",
                masked_identifier="****23",
                kyc_status="verified",
                verified_at=now,
            )
        )
    return {
        "employer": employer,
        "worker": worker,
        "assignment": assignment_id,
        "day": day_id,
        "tranche": tranche_id,
        "capture": capture_id,
    }


async def _wait_for_assignment_lock_waiters(sessionmaker: Any, count: int) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    observed = 0
    while loop.time() < deadline:
        async with UnitOfWork(sessionmaker) as observer:
            observed = int(
                await observer.session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type='Lock' AND pid <> pg_backend_pid() "
                        "AND query ILIKE '%booking_assignments%'"
                    )
                )
                or 0
            )
        if observed >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"expected {count} PostgreSQL assignment lock waiters, observed {observed}"
    )


async def test_operation_intent_is_durable_ack_is_not_settlement_and_replay_is_stable(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _escrow_capture(sessionmaker, frozen_clock.now())

    class CommittedIntentProvider(SyntheticMockProvider):
        async def submit(self, intent: Any) -> Any:
            # A fresh PostgreSQL session must see the committed intent before
            # external provider code is entered.
            async with UnitOfWork(sessionmaker) as provider_observer:
                operation = await provider_observer.session.scalar(
                    select(PaymentOperation).where(
                        PaymentOperation.operation_key == intent.operation_key
                    )
                )
                call = await provider_observer.session.scalar(
                    select(ProviderCall).where(ProviderCall.idempotency_ref == intent.operation_key)
                )
                assert operation is not None and operation.status == "SUBMITTED"
                assert call is not None and call.status == "submitted"
                assert call.attempts == 1
            return await super().submit(intent)

    provider = CommittedIntentProvider()
    args = {
        "settings": test_settings,
        "provider": provider,
        "assignment_id": ids["assignment"],
        "tranche_id": ids["tranche"],
        "capture_id": ids["capture"],
        "kind": "RELEASE",
        "amount_paise": 4_000,
        "occurrence_key": "earned-tranche-release-1",
    }
    first = await submit_synthetic_operation(sessionmaker, **args)
    replay = await submit_synthetic_operation(sessionmaker, **args)
    assert first["status"] == "SUBMITTED"
    assert first["movement_confirmed"] is False
    assert replay["replayed"] is True
    assert replay["operation_key"] == first["operation_key"]
    assert provider.submission_calls == 1
    assert provider.logical_effects == 1

    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.scalar(select(PaymentOperation))
        call = await uow.session.scalar(select(ProviderCall))
        assert operation is not None and operation.confirmed_amount_paise is None
        assert operation.status == "SUBMITTED"
        assert call is not None and call.status == "succeeded"
        assert call.response["economic_movement_confirmed"] is False
        assert await uow.session.scalar(select(LedgerGroup.id)) is None

    with pytest.raises(Conflict) as posting_error:
        async with UnitOfWork(sessionmaker) as uow:
            await post_confirmed_group(
                uow.session,
                kind=PostingKind.RELEASE,
                tranche_id=ids["tranche"],
                assignment_id=ids["assignment"],
                event_key="synthetic-ack-must-not-post",
                evidence=ConfirmedEvidence(
                    provider_reference=str(first["provider_reference"]),
                    confirmed_amount_paise=4_000,
                    confirmed_at=frozen_clock.now(),
                ),
                operation_id=uuid.UUID(str(first["operation_id"])),
                gross_amount_paise=4_000,
            )
    assert posting_error.value.details["reason"] == "operation_confirmation_evidence_mismatch"

    with pytest.raises(DBAPIError):
        async with UnitOfWork(sessionmaker) as uow:
            operation = await uow.session.scalar(select(PaymentOperation).with_for_update())
            assert operation is not None
            operation.requested_amount_paise = 4_001
            await uow.session.flush()

    with pytest.raises(Conflict) as identity_error:
        await submit_synthetic_operation(sessionmaker, **{**args, "amount_paise": 4_001})
    assert identity_error.value.details["reason"] == "financial_operation_identity_conflict"
    with pytest.raises(Conflict) as capacity_error:
        await submit_synthetic_operation(
            sessionmaker,
            **{**args, "amount_paise": 6_001, "occurrence_key": "second-operation"},
        )
    assert capacity_error.value.details["reason"] == "capture_capacity_exceeded"


async def test_synthetic_provider_evidence_survives_local_persistence_failure_and_restart(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    """Independent synthetic state recovers acceptance after app-side commit failure."""
    ids = await _escrow_capture(sessionmaker, frozen_clock.now())
    provider_state = tmp_path / "synthetic-provider-state.json"
    provider = SyntheticMockProvider(state_path=provider_state)
    args = {
        "settings": test_settings,
        "provider": provider,
        "assignment_id": ids["assignment"],
        "tranche_id": ids["tranche"],
        "capture_id": ids["capture"],
        "kind": "RELEASE",
        "amount_paise": 4_000,
        "occurrence_key": "restart-recovery-after-local-failure",
    }
    operation_key = _stable_operation_key(
        assignment_id=ids["assignment"],
        tranche_id=ids["tranche"],
        capture_id=ids["capture"],
        kind="RELEASE",
        occurrence_key=args["occurrence_key"],
    )

    def fail_evidence_commit(session: Session, _flush_context: Any, _instances: Any) -> None:
        for obj in session.dirty:
            if (
                isinstance(obj, PaymentOperation)
                and obj.provider_reference is not None
                and inspect(obj).attrs.provider_reference.history.has_changes()
            ):
                raise RuntimeError("synthetic injected local evidence commit failure")

    event.listen(Session, "before_flush", fail_evidence_commit)
    try:
        with pytest.raises(RuntimeError, match="injected local evidence commit failure"):
            await submit_synthetic_operation(sessionmaker, **args)
    finally:
        event.remove(Session, "before_flush", fail_evidence_commit)
    async with UnitOfWork(sessionmaker) as uow:
        operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        calls = (await uow.session.execute(select(ProviderCall))).scalars().all()
        assert len(operations) == 1 and operations[0].status == "SUBMITTED"
        assert operations[0].provider_reference is None
        assert len(calls) == 1 and calls[0].status == "submitted"
        assert calls[0].attempts == 1
        assert await uow.session.scalar(select(LedgerGroup.id)) is None

    # Destroy the original object and load only the provider-owned durable file.
    restarted = SyntheticMockProvider(state_path=provider_state)
    reference = restarted.reference_for_operation(operation_key)
    assert reference is not None
    recovered = await restarted.lookup(reference)
    assert recovered.outcome.value == "accepted"
    assert recovered.provider_reference == reference
    assert restarted.submission_calls == 1
    assert restarted.logical_effects == 1
    assert provider.submission_calls == 1
    assert provider.logical_effects == 1


async def test_unknown_operation_keeps_capture_capacity_reserved(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _escrow_capture(sessionmaker, frozen_clock.now())
    op_key = _stable_operation_key(
        assignment_id=ids["assignment"],
        tranche_id=ids["tranche"],
        capture_id=ids["capture"],
        kind="REFUND",
        occurrence_key="ambiguous-refund",
    )
    provider = SyntheticMockProvider({op_key: "timeout_uncertain"})
    args = {
        "settings": test_settings,
        "provider": provider,
        "assignment_id": ids["assignment"],
        "tranche_id": ids["tranche"],
        "capture_id": ids["capture"],
        "kind": "REFUND",
        "amount_paise": 7_000,
        "occurrence_key": "ambiguous-refund",
    }
    result = await submit_synthetic_operation(sessionmaker, **args)
    assert result["status"] == "UNKNOWN"
    assert result["movement_confirmed"] is False
    with pytest.raises(Conflict) as capacity_error:
        await submit_synthetic_operation(
            sessionmaker,
            **{
                **args,
                "kind": "RELEASE",
                "amount_paise": 4_000,
                "occurrence_key": "cannot-use-reserved-capacity",
            },
        )
    assert capacity_error.value.details["reason"] == "capture_capacity_exceeded"
    replay = await submit_synthetic_operation(sessionmaker, **args)
    assert replay["replayed"] is True
    assert provider.submission_calls == 1
    assert provider.logical_effects == 0
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.scalar(select(PaymentOperation))
        assert operation is not None and operation.status == "UNKNOWN"
        assert operation.attempts == 1


async def test_concurrent_same_key_conflicting_intent_fails_before_second_submission(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    class CountingProvider(SyntheticMockProvider):
        def __init__(self) -> None:
            super().__init__()
            self.submissions = 0

        async def submit(self, intent: Any) -> Any:
            self.submissions += 1
            return await super().submit(intent)

    ids = await _escrow_capture(sessionmaker, frozen_clock.now())
    provider = CountingProvider()

    async def reserve(amount: int) -> Any:
        return await submit_synthetic_operation(
            sessionmaker,
            settings=test_settings,
            provider=provider,
            assignment_id=ids["assignment"],
            tranche_id=ids["tranche"],
            capture_id=ids["capture"],
            kind="RELEASE",
            amount_paise=amount,
            occurrence_key="same-key-conflicting-concurrent-amount",
        )

    lock_acquired = asyncio.Event()
    release_lock = asyncio.Event()

    async def hold_assignment_lock() -> None:
        async with UnitOfWork(sessionmaker) as holder:
            await holder.session.scalar(
                select(BookingAssignment)
                .where(BookingAssignment.id == ids["assignment"])
                .with_for_update()
            )
            lock_acquired.set()
            await release_lock.wait()

    holder_task = asyncio.create_task(hold_assignment_lock())
    await lock_acquired.wait()
    first_task = asyncio.create_task(reserve(3_000))
    second_task = asyncio.create_task(reserve(4_000))
    try:
        await _wait_for_assignment_lock_waiters(sessionmaker, 2)
    finally:
        release_lock.set()
        await holder_task

    results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    successes = [result for result in results if isinstance(result, dict)]
    conflicts = [result for result in results if isinstance(result, Conflict)]
    assert len(successes) == len(conflicts) == 1
    assert conflicts[0].details["reason"] == "financial_operation_identity_conflict"
    assert provider.submissions == 1
    async with UnitOfWork(sessionmaker) as uow:
        operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        calls = (await uow.session.execute(select(ProviderCall))).scalars().all()
        assert len(operations) == len(calls) == 1
        assert operations[0].requested_amount_paise in {3_000, 4_000}
        assert operations[0].provider_reference is not None
        assert calls[0].attempts == 1


async def test_competing_reservations_serialize_against_authoritative_capture_capacity(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    """Independent requests contend on the real assignment row before capacity read."""

    class CountingProvider(SyntheticMockProvider):
        def __init__(self) -> None:
            super().__init__()
            self.submissions = 0

        async def submit(self, intent: Any) -> Any:
            self.submissions += 1
            return await super().submit(intent)

    ids = await _escrow_capture(sessionmaker, frozen_clock.now(), capture_paise=100_000)
    provider = CountingProvider()

    async def reserve(amount: int, occurrence: str) -> Any:
        return await submit_synthetic_operation(
            sessionmaker,
            settings=test_settings,
            provider=provider,
            assignment_id=ids["assignment"],
            tranche_id=ids["tranche"],
            capture_id=ids["capture"],
            kind="RELEASE",
            amount_paise=amount,
            occurrence_key=occurrence,
        )

    lock_acquired = asyncio.Event()
    release_lock = asyncio.Event()

    async def hold_assignment_lock() -> None:
        async with UnitOfWork(sessionmaker) as holder:
            await holder.session.scalar(
                select(BookingAssignment)
                .where(BookingAssignment.id == ids["assignment"])
                .with_for_update()
            )
            lock_acquired.set()
            await release_lock.wait()

    holder_task = asyncio.create_task(hold_assignment_lock())
    await lock_acquired.wait()
    first_task = asyncio.create_task(reserve(70_000, "capacity-70k"))
    second_task = asyncio.create_task(reserve(60_000, "capacity-60k"))
    try:
        # Observe both independent PostgreSQL backends waiting on the held row;
        # this is explicit lock-wait evidence, not an assumed race from gather().
        await _wait_for_assignment_lock_waiters(sessionmaker, 2)
    finally:
        release_lock.set()
        await holder_task

    results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    assert sum(isinstance(result, Conflict) for result in results) == 1
    successful = [result for result in results if isinstance(result, dict)]
    assert len(successful) == 1
    assert successful[0]["status"] == "SUBMITTED"
    assert provider.submissions == 1
    async with UnitOfWork(sessionmaker) as uow:
        operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        calls = (await uow.session.execute(select(ProviderCall))).scalars().all()
        assert len(operations) == 1
        assert operations[0].requested_amount_paise in {60_000, 70_000}
        assert len(calls) == 1 and calls[0].attempts == 1
        outstanding = sum(
            row.requested_amount_paise
            for row in operations
            if row.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"}
        )
        assert outstanding <= 100_000


async def test_definitive_no_effect_failure_releases_only_its_reservation(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _escrow_capture(sessionmaker, frozen_clock.now(), capture_paise=100_000)
    rejected_key = _stable_operation_key(
        assignment_id=ids["assignment"],
        tranche_id=ids["tranche"],
        capture_id=ids["capture"],
        kind="RELEASE",
        occurrence_key="known-no-effect-70k",
    )
    provider = SyntheticMockProvider({rejected_key: "reject"})
    common = {
        "settings": test_settings,
        "provider": provider,
        "assignment_id": ids["assignment"],
        "tranche_id": ids["tranche"],
        "capture_id": ids["capture"],
        "kind": "RELEASE",
    }
    rejected = await submit_synthetic_operation(
        sessionmaker,
        **common,
        amount_paise=70_000,
        occurrence_key="known-no-effect-70k",
    )
    assert rejected["status"] == "FAILED"
    assert provider.submission_calls == 1
    assert provider.logical_effects == 0
    accepted = await submit_synthetic_operation(
        sessionmaker,
        **common,
        amount_paise=60_000,
        occurrence_key="replacement-60k",
    )
    assert accepted["status"] == "SUBMITTED"
    assert provider.submission_calls == 2
    assert provider.logical_effects == 1
    async with UnitOfWork(sessionmaker) as uow:
        operations = (await uow.session.execute(select(PaymentOperation))).scalars().all()
        calls = (await uow.session.execute(select(ProviderCall))).scalars().all()
        assert {row.status for row in operations} == {"FAILED", "SUBMITTED"}
        outstanding = sum(
            row.requested_amount_paise
            for row in operations
            if row.status in {"REQUESTED", "SUBMITTED", "UNKNOWN"}
        )
        assert outstanding == 60_000
        assert len(calls) == 2
        assert sum(call.status == "failed" for call in calls) == 1
        assert sum(call.status == "succeeded" for call in calls) == 1


async def test_provider_execution_is_refused_in_production(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    from app.core.errors import ServiceUnavailable

    ids = await _escrow_capture(sessionmaker, frozen_clock.now())
    prod_settings = test_settings.model_copy(update={"app_env": AppEnv.PROD})
    with pytest.raises(ServiceUnavailable):
        await submit_synthetic_operation(
            sessionmaker,
            settings=prod_settings,
            provider=SyntheticMockProvider(),
            assignment_id=ids["assignment"],
            tranche_id=ids["tranche"],
            capture_id=ids["capture"],
            kind="RELEASE",
            amount_paise=100,
            occurrence_key="prod-disabled",
        )
    async with UnitOfWork(sessionmaker) as uow:
        assert await uow.session.scalar(select(PaymentOperation.id)) is None


async def test_concurrent_same_intent_submits_once_with_independent_postgres_sessions(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    class CountingProvider(SyntheticMockProvider):
        submissions = 0

        async def submit(self, intent: Any) -> Any:
            self.submissions += 1
            await asyncio.sleep(0.05)
            return await super().submit(intent)

    ids = await _escrow_capture(sessionmaker, frozen_clock.now())
    provider = CountingProvider()
    args = {
        "settings": test_settings,
        "provider": provider,
        "assignment_id": ids["assignment"],
        "tranche_id": ids["tranche"],
        "capture_id": ids["capture"],
        "kind": "RELEASE",
        "amount_paise": 3_000,
        "occurrence_key": "concurrent-workflow-occurrence",
    }
    first, second = await asyncio.gather(
        submit_synthetic_operation(sessionmaker, **args),
        submit_synthetic_operation(sessionmaker, **args),
    )
    assert first["operation_id"] == second["operation_id"]
    assert provider.submissions == 1
    async with UnitOfWork(sessionmaker) as uow:
        assert len((await uow.session.execute(select(PaymentOperation))).scalars().all()) == 1
        calls = (await uow.session.execute(select(ProviderCall))).scalars().all()
        assert len(calls) == 1 and calls[0].attempts == 1
