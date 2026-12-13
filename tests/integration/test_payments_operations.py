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
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from tests.integration.test_honour_engine import add_assignment, add_user, add_workday

pytestmark = pytest.mark.integration


async def _escrow_capture(sessionmaker: Any, now: dt.datetime) -> dict[str, uuid.UUID]:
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
                amount_paise=10_000,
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
                expected_paise=10_000,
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
                actual_paise=10_000,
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


async def test_operation_intent_is_durable_ack_is_not_settlement_and_replay_is_stable(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any
) -> None:
    ids = await _escrow_capture(sessionmaker, frozen_clock.now())
    args = {
        "settings": test_settings,
        "provider": SyntheticMockProvider(),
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
    args = {
        "settings": test_settings,
        "provider": SyntheticMockProvider({op_key: "timeout_uncertain"}),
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
    async with UnitOfWork(sessionmaker) as uow:
        operation = await uow.session.scalar(select(PaymentOperation))
        assert operation is not None and operation.status == "UNKNOWN"
        assert operation.attempts == 1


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
