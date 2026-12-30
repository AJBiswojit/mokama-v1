"""RECORD_ONLY parity for the deferred 50% employer-cancellation guarantee (D-16-O).

A trusted arrival (employer-confirmed clock-in) followed by an employer cancellation
while CLOCKED_IN records the guarantee as durable evidence and an external payment
obligation. The worker later clocks out and the session is approved. The collectible
obligation must equal max(earned, guarantee) on a 40 000-paise base with a 20 000
guarantee, without ESCROW movement, duplicate obligations or invented receipts.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.payments import ExternalPaymentRecord
from app.db.models.work import HourlySession, HourlySessionEvent
from app.modules.payments import cancellation as pay_cancellation
from app.modules.payments import service as pay_service
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_work_hourly_concurrency import _trusted_arrival
from tests.integration.test_work_hourly_execution import (
    START,
    _seed_hourly,
    _settings,
    _tranche_ops,
)

pytestmark = pytest.mark.integration


async def _records(sessionmaker: Any, session_id: uuid.UUID) -> list[ExternalPaymentRecord]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.execute(
                    select(ExternalPaymentRecord).where(
                        ExternalPaymentRecord.session_id == session_id
                    )
                )
            )
            .scalars()
            .all()
        )
    return sorted(rows, key=lambda r: r.kind)


async def _session(sessionmaker: Any, session_id: uuid.UUID) -> HourlySession:
    row: HourlySession
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
    return row


@pytest.mark.parametrize(
    ("earned_minutes", "collectible"),
    [
        (60, 20_000),  # earned 10 000 < guarantee 20 000 -> collectible 20 000
        (120, 20_000),  # earned 20 000 == guarantee 20 000 -> collectible 20 000
        (180, 30_000),  # earned 30 000 > guarantee 20 000 -> collectible 30 000
    ],
)
async def test_record_only_deferred_guarantee_matches_escrow_entitlement(
    sessionmaker: Any,
    truncate_tables: None,
    earned_minutes: int,
    collectible: int,
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)

    async with UnitOfWork(sessionmaker) as uow:
        await pay_cancellation.cancel_with_settlement(
            uow.session,
            job_id=job_id,
            actor=employer,
            worker_cancel=False,
            reason="employer cancels while the worker is on shift",
            now=START + dt.timedelta(minutes=30),
            settings=_settings(),
        )
    # Guarantee is durable evidence and an obligation at 20 000 before the clock-out.
    async with UnitOfWork(sessionmaker) as uow:
        evidence = (
            await uow.session.execute(
                select(HourlySessionEvent.evidence).where(
                    HourlySessionEvent.session_id == session_id,
                    HourlySessionEvent.reason == "employer_cancel_compensation",
                )
            )
        ).scalar_one()
    assert evidence["obligation_paise"] == 20_000
    (primary,) = await _records(sessionmaker, session_id)
    assert primary.agreed_due_paise == 20_000 and primary.balance_paise == 20_000

    out_at = START + dt.timedelta(minutes=earned_minutes)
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

    hourly = await _session(sessionmaker, session_id)
    assert hourly.status in {"APPROVED", "AUTO_APPROVED"}
    assert await _tranche_ops(sessionmaker, session_id) == []  # no ESCROW movement

    records = await _records(sessionmaker, session_id)
    total_due = sum(r.agreed_due_paise for r in records)
    assert total_due == collectible, [(r.kind, r.agreed_due_paise) for r in records]
    assert sum(r.balance_paise for r in records) == collectible
    kinds = sorted(r.kind for r in records)
    assert kinds == (
        ["primary"] if collectible == 20_000 else ["cancellation_supplement", "primary"]
    )
    assert len({(r.kind, r.occurrence_key) for r in records}) == len(records)  # no duplicates

    # Counterparty confirmation drains each obligation in turn: primary first, then the
    # supplement. The worker confirms the employer's declaration and vice versa.
    for record in sorted(records, key=lambda r: r.kind != "primary"):
        declared = await _declare_collectible(
            sessionmaker,
            actor_id=employer,
            session_id=session_id,
            amount=record.balance_paise,
            now=out_at + dt.timedelta(hours=1),
        )
        await _confirm(
            sessionmaker,
            actor_id=worker,
            declaration_id=declared,
            now=out_at + dt.timedelta(hours=2),
        )

    settled = await _records(sessionmaker, session_id)
    assert sum(r.confirmed_total_paise for r in settled) == collectible
    assert sum(r.balance_paise for r in settled) == 0
    assert sum(r.agreed_due_paise for r in settled) == collectible  # immutable amounts
    assert {r.state for r in settled} == {"SETTLED"}
    assert (await _session(sessionmaker, session_id)).payment_state == "SETTLED"

    # Replaying the confirmation is refused and changes no money.
    before = [(r.confirmed_total_paise, r.balance_paise) for r in settled]
    with pytest.raises(Conflict):
        await _confirm(
            sessionmaker,
            actor_id=worker,
            declaration_id=declared,
            now=out_at + dt.timedelta(hours=3),
        )
    after = [
        (r.confirmed_total_paise, r.balance_paise) for r in await _records(sessionmaker, session_id)
    ]
    assert before == after


async def _declare_collectible(
    sessionmaker: Any, *, actor_id: uuid.UUID, session_id: uuid.UUID, amount: int, now: dt.datetime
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


async def _confirm(
    sessionmaker: Any, *, actor_id: uuid.UUID, declaration_id: uuid.UUID, now: dt.datetime
) -> None:
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=actor_id,
            declaration_id=declaration_id,
            decision="confirm",
            now=now,
            settings=_settings(),
        )
