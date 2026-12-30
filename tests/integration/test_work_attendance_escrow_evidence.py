"""ESCROW financial evidence for attendance adjudication (D-16-O, real PostgreSQL).

Base 40 000 paise, funded ESCROW. The worker clocked in but the employer never confirmed,
so the employer cancellation records the existing unconfirmed-arrival guarantee of 10 000.
A subsequent, independently checked QUALIFYING_ARRIVAL finding establishes the 50 %
protection, raising the held guarantee to 20 000. Settlement then runs through the supported
provider-confirmation path, with replayed provider events and exact ledger conservation.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.trust_ops import HonourEvent
from app.db.models.work import HourlySession, HourlySessionEvent
from app.modules.payments import cancellation as pay_cancellation
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_work_hourly_attendance_finding import (
    ARRIVAL,
    CANCEL_AT,
    _admin,
    _worker_clock_in_only,
)
from tests.integration.test_work_hourly_attendance_finding import (
    _decide as service_decide,
)
from tests.integration.test_work_hourly_attendance_finding import (
    _propose as service_propose,
)
from tests.integration.test_work_hourly_concurrency import _settle_at_deadline
from tests.integration.test_work_hourly_execution import (
    START,
    _seed_hourly,
    _settings,
    _tranche_ops,
)
from tests.integration.test_work_hourly_provider_confirmation import (
    _assert_settled,
    _ledger_snapshot,
    _settle_through_provider,
    _tranche_ids_for,
    settings_for,
)

pytestmark = pytest.mark.integration


async def _escrow_cancelled(sessionmaker: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """ESCROW session: unconfirmed worker clock-in, then employer cancellation while on shift."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        await pay_cancellation.cancel_with_settlement(
            uow.session,
            job_id=job_id,
            actor=employer,
            worker_cancel=False,
            reason="employer cancels while the worker is on shift",
            now=CANCEL_AT,
            settings=_settings(),
        )
    return employer, worker, session_id


async def _op_tuples(sessionmaker: Any, session_id: uuid.UUID) -> list[tuple[Any, ...]]:
    ops = await _tranche_ops(sessionmaker, session_id)
    return sorted(
        (op.kind, op.operation_key, op.status, op.requested_amount_paise, op.confirmed_amount_paise)
        for op in ops
    )


async def _honour_rows(sessionmaker: Any) -> list[tuple[str, int]]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (await uow.session.execute(select(HonourEvent))).scalars().all()
    return sorted((row.event_type, int(row.delta)) for row in rows)


async def _held_obligation(sessionmaker: Any, session_id: uuid.UUID) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        evidence = (
            await uow.session.execute(
                select(HourlySessionEvent.evidence)
                .where(
                    HourlySessionEvent.session_id == session_id,
                    HourlySessionEvent.reason == "employer_cancel_compensation_hold",
                )
                .order_by(HourlySessionEvent.created_at.desc())
                .limit(1)
            )
        ).scalar_one()
    return int(evidence["obligation_paise"])


async def _finding(sessionmaker: Any, session_id: uuid.UUID, at: dt.datetime) -> dict[str, Any]:
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await service_propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=at,
    )
    return await service_decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=at + dt.timedelta(minutes=1),
    )


@pytest.mark.parametrize(
    ("earned_minutes", "released", "refunded"),
    [
        (60, 20_000, 20_000),  # A: earned 10 000 -> protected 20 000
        (120, 20_000, 20_000),  # B: earned 20 000 -> protected 20 000
        (180, 30_000, 10_000),  # C: earned 30 000 -> protected 30 000
    ],
)
async def test_finding_raises_unconfirmed_guarantee_to_fifty_percent_through_settlement(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    earned_minutes: int,
    released: int,
    refunded: int,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    _employer, worker, session_id = await _escrow_cancelled(sessionmaker)
    job_id = await _job_of(sessionmaker, session_id)

    # Existing unconfirmed-arrival guarantee: the 25 % late-cancellation compensation.
    assert await _held_obligation(sessionmaker, session_id) == 10_000
    assert await _tranche_ops(sessionmaker, session_id) == []  # held, nothing moved

    result = await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=5))
    assert result["money_effect"] == "held_protected_floor"
    assert await _held_obligation(sessionmaker, session_id) == 20_000  # 50 % of 40 000
    assert await _tranche_ops(sessionmaker, session_id) == []  # still protected, not moved

    # Earned minutes run from the actual clock-in, so worked minutes equal the scenario value.
    out_at = ARRIVAL + dt.timedelta(minutes=earned_minutes)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )
    await _settle_at_deadline(sessionmaker, session_id, out_at)
    tranche_ids = await _tranche_ids_for(sessionmaker, session_id)
    await _settle_through_provider(
        sessionmaker, settings, frozen_clock, session_id, tranche_ids, out_at
    )
    await _assert_settled(
        sessionmaker,
        session_id,
        job_id,
        tranche_ids,
        out_at,
        released=released,
        refunded=refunded,
    )


async def test_negative_finding_leaves_the_settlement_unchanged_with_no_adverse_effect(
    sessionmaker: Any, truncate_tables: None
) -> None:
    _employer, _worker, session_id = await _escrow_cancelled(sessionmaker)
    before = await _held_obligation(sessionmaker, session_id)
    honour_before = await _honour_rows(sessionmaker)
    ledger_before = await _ledger_snapshot(
        sessionmaker, await _tranche_ids_for(sessionmaker, session_id)
    )

    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await service_propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="NOT_ESTABLISHED",
        arrival=None,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    result = await service_decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )
    assert result["money_effect"] == "none_negative"
    assert await _held_obligation(sessionmaker, session_id) == before == 10_000
    assert (
        await _ledger_snapshot(sessionmaker, await _tranche_ids_for(sessionmaker, session_id))
        == ledger_before
    )

    # No penalty, fraud finding, Honour deduction or forfeiture from a negative finding.
    assert await _honour_rows(sessionmaker) == honour_before


async def test_worker_only_clock_in_never_raises_the_guarantee(
    sessionmaker: Any, truncate_tables: None
) -> None:
    _employer, _worker, session_id = await _escrow_cancelled(sessionmaker)
    # No finding exists: the unconfirmed clock-in must not lift the guarantee above 10 000.
    assert await _held_obligation(sessionmaker, session_id) == 10_000
    async with UnitOfWork(sessionmaker) as uow:
        status = await uow.session.raw.scalar(
            select(HourlySession.status).where(HourlySession.id == session_id)
        )
    # Cancelled while on shift: the session stays in progress with the principal held.
    assert status == "CLOCKED_IN"


async def test_settled_money_is_never_reversed_by_a_late_finding(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, test_settings: Any, tmp_path: Any
) -> None:
    settings = settings_for(test_settings, tmp_path)
    _employer, worker, session_id = await _escrow_cancelled(sessionmaker)
    out_at = START + dt.timedelta(minutes=60)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )
    await _settle_at_deadline(sessionmaker, session_id, out_at)
    tranche_ids = await _tranche_ids_for(sessionmaker, session_id)
    await _settle_through_provider(
        sessionmaker, settings, frozen_clock, session_id, tranche_ids, out_at
    )
    settled_ledger = await _ledger_snapshot(sessionmaker, tranche_ids)
    settled_ops = await _op_tuples(sessionmaker, session_id)

    result = await _finding(sessionmaker, session_id, out_at + dt.timedelta(days=2))
    assert result["money_effect"] == "none_settled_review"
    assert await _ledger_snapshot(sessionmaker, tranche_ids) == settled_ledger
    assert await _op_tuples(sessionmaker, session_id) == settled_ops


async def test_replayed_decision_and_proposal_cannot_double_protect(
    sessionmaker: Any, truncate_tables: None
) -> None:
    _employer, _worker, session_id = await _escrow_cancelled(sessionmaker)
    maker, checker = await _admin(sessionmaker), await _admin(sessionmaker)
    approval = await service_propose(
        sessionmaker,
        actor=maker,
        session_id=session_id,
        determination="QUALIFYING_ARRIVAL",
        arrival=ARRIVAL,
        now=CANCEL_AT + dt.timedelta(minutes=5),
    )
    await service_decide(
        sessionmaker,
        actor=checker,
        approval_id=approval,
        accept=True,
        now=CANCEL_AT + dt.timedelta(minutes=6),
    )
    held_once = await _held_obligation(sessionmaker, session_id)
    assert held_once == 20_000

    with pytest.raises(Conflict):
        await service_decide(
            sessionmaker,
            actor=checker,
            approval_id=approval,
            accept=True,
            now=CANCEL_AT + dt.timedelta(minutes=7),
        )
    with pytest.raises(Conflict):
        await service_propose(
            sessionmaker,
            actor=maker,
            session_id=session_id,
            determination="QUALIFYING_ARRIVAL",
            arrival=ARRIVAL,
            now=CANCEL_AT + dt.timedelta(minutes=8),
        )
    assert await _held_obligation(sessionmaker, session_id) == held_once


async def _job_of(sessionmaker: Any, session_id: uuid.UUID) -> uuid.UUID:
    job_id: uuid.UUID
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, row.assignment_id)
        job_id = assignment.job_id
    return job_id
