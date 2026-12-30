"""Hourly cancellation settlements carried through final provider confirmation.

Two groups of evidence, both on a 40 000-paise base principal (rate 10 000 per hour):

* Both forced commit orders (``_run_ordering``) for an employer cancellation with no
  trusted arrival (25 % tier, guarantee 10 000 equal to the 60-minute earned wage).
* A trusted-arrival cancellation while CLOCKED_IN (50 % guarantee, 20 000) with a
  later legitimate clock-out and approval, for earned wages of 10 000, 20 000 and
  30 000 (D-16-O: protected = max(earned, guarantee)).

Each path continues through the real outbox publisher, the real synthetic dispatcher and
signed provider webhooks, then replays every confirmation. The assertions cover operation
identity, confirmed amounts, ledger balance, replay stability, the released/refunded
split, the Honour effects and the terminal payment state.
"""

from __future__ import annotations

import datetime as dt
import uuid
from base64 import urlsafe_b64encode
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.payments import EscrowTranche, FundingOrder, LedgerEntry, LedgerGroup
from app.db.models.trust_ops import HonourEvent
from app.db.models.work import HourlySessionEvent
from app.modules.payments import cancellation as pay_cancellation
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_escrow_lifecycle import event, publish
from tests.integration.test_escrow_lifecycle import settings_for as escrow_settings_for
from tests.integration.test_work_hourly_concurrency import (
    _run_ordering,
    _session,
    _settle_at_deadline,
    _trusted_arrival,
)
from tests.integration.test_work_hourly_execution import (
    START,
    _seed_hourly,
    _settings,
    _tranche_ops,
)

pytestmark = pytest.mark.integration


def settings_for(base: Any, tmp_path: Any) -> Any:
    """Escrow settings plus the identity key that notification delivery needs."""
    return escrow_settings_for(base, tmp_path).model_copy(
        update={"identity_encryption_keys": [urlsafe_b64encode(bytes(range(32))).decode()]}
    )


async def _ledger_snapshot(sessionmaker: Any, tranche_ids: set[uuid.UUID]) -> list[tuple[str, int]]:
    """Every ledger entry for the given tranches' groups, as a comparable list."""
    async with UnitOfWork(sessionmaker) as uow:
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(LedgerGroup.tranche_id.in_(tranche_ids))
                )
            )
            .scalars()
            .all()
        )
        entries: list[tuple[str, int]] = []
        for group in groups:
            rows = (
                (
                    await uow.session.execute(
                        select(LedgerEntry).where(LedgerEntry.entry_group_id == group.id)
                    )
                )
                .scalars()
                .all()
            )
            entries.extend((row.direction, row.amount_paise) for row in rows)
    return sorted(entries)


async def _tranche_ids_for(sessionmaker: Any, session_id: uuid.UUID) -> set[uuid.UUID]:
    ops = await _tranche_ops(sessionmaker, session_id)
    return {op.tranche_id for op in ops if op.tranche_id is not None}


async def _record_provider_order_refs(sessionmaker: Any, tranche_ids: set[uuid.UUID]) -> None:
    """The hourly fixture credits the captured principal directly, bypassing checkout.

    Real checkout records the provider order reference (dispatcher.py ~399), which the
    refund scope requires; record the same field for the captured funding order.
    """
    async with UnitOfWork(sessionmaker) as uow:
        orders = (
            (
                await uow.session.execute(
                    select(FundingOrder).where(FundingOrder.tranche_id.in_(tranche_ids))
                )
            )
            .scalars()
            .all()
        )
        for order in orders:
            order.provider_order_id = order.provider_order_id or f"order:{order.id}"


async def _settle_through_provider(
    sessionmaker: Any,
    settings: Any,
    frozen_clock: Any,
    session_id: uuid.UUID,
    tranche_ids: set[uuid.UUID],
    out_at: dt.datetime,
) -> None:
    """Submit every pending operation, confirm each one, then replay every confirmation."""
    await _record_provider_order_refs(sessionmaker, tranche_ids)
    frozen_clock.set(out_at + dt.timedelta(hours=25))
    await publish(sessionmaker, settings, frozen_clock)
    submitted = await _tranche_ops(sessionmaker, session_id)
    assert submitted and all(
        op.status == "SUBMITTED" and op.provider_reference for op in submitted
    ), [(op.kind, op.status) for op in submitted]

    for op in submitted:
        kind = "release.settled" if op.kind == "RELEASE" else "refund.processed"
        confirmation = {
            "kind": kind,
            "operation_key": op.operation_key,
            "provider_reference": op.provider_reference,
            "amount_paise": op.requested_amount_paise,
        }
        await event(sessionmaker, settings, frozen_clock, **confirmation)
        await publish(sessionmaker, settings, frozen_clock)
        ledger_after_first = await _ledger_snapshot(sessionmaker, tranche_ids)

        # Replay of the same provider event identity must not change money or ledger.
        event_id = str(uuid.uuid4())
        await event(sessionmaker, settings, frozen_clock, event_id=event_id, **confirmation)
        await event(sessionmaker, settings, frozen_clock, event_id=event_id, **confirmation)
        await publish(sessionmaker, settings, frozen_clock)
        assert await _ledger_snapshot(sessionmaker, tranche_ids) == ledger_after_first


async def _assert_settled(
    sessionmaker: Any,
    session_id: uuid.UUID,
    job_id: uuid.UUID,
    tranche_ids: set[uuid.UUID],
    out_at: dt.datetime,
    *,
    released: int,
    refunded: int,
) -> None:
    final_ops = await _tranche_ops(sessionmaker, session_id)
    assert sum(op.requested_amount_paise for op in final_ops if op.kind == "RELEASE") == released
    assert sum(op.requested_amount_paise for op in final_ops if op.kind == "REFUND") == refunded
    assert released + refunded == 40_000  # the whole base principal is conserved
    assert len({op.operation_key for op in final_ops}) == len(final_ops)
    assert len({op.id for op in final_ops}) == len(final_ops)
    for op in final_ops:
        assert op.status == "CONFIRMED", (op.kind, op.status)
        assert op.confirmed_amount_paise == op.requested_amount_paise

    # Every tranche reaches its terminal settled state with no open obligation.
    async with UnitOfWork(sessionmaker) as uow:
        tranches = (
            (
                await uow.session.execute(
                    select(EscrowTranche).where(EscrowTranche.id.in_(tranche_ids))
                )
            )
            .scalars()
            .all()
        )
    assert tranches and all(t.status != "FUNDED" for t in tranches), [t.status for t in tranches]

    entries = await _ledger_snapshot(sessionmaker, tranche_ids)
    debits = sum(amount for direction, amount in entries if direction == "debit")
    total_credit = sum(amount for direction, amount in entries if direction == "credit")
    assert debits == total_credit and debits > 0

    # Honour: an unpaid cancellation settlement writes no completed-work or penalty event.
    async with UnitOfWork(sessionmaker) as uow:
        honour = (
            (await uow.session.execute(select(HonourEvent).where(HonourEvent.job_id == job_id)))
            .scalars()
            .all()
        )
    assert [(e.event_type, e.delta) for e in honour] == []

    final = await _session(sessionmaker, session_id)
    assert final.clock_out_at == out_at and final.worked_minutes is not None
    assert final.clock_in_at is not None  # attendance evidence is never erased
    assert final.status in {"AUTO_APPROVED", "PAID"}, final.status
    assert final.payment_state == "SETTLED"


@pytest.mark.parametrize("holder", ["clock_out_first", "cancel_first"])
async def test_both_orderings_settle_the_principal_through_provider_confirmation(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    holder: str,
) -> None:
    settings = settings_for(test_settings, tmp_path)
    _employer, _worker, job_id, session_id = await _run_ordering(sessionmaker, holder)
    row = await _session(sessionmaker, session_id)
    assert row.clock_out_at is not None and row.worked_minutes == 60
    out_at = row.clock_out_at
    if holder == "cancel_first":
        # Attendance was resolved after the hold; approval (auto-approve) creates the ops.
        await _settle_at_deadline(sessionmaker, session_id, out_at)
    ops_before = await _tranche_ops(sessionmaker, session_id)
    assert {op.kind for op in ops_before} == {"RELEASE", "REFUND"}
    tranche_ids = await _tranche_ids_for(sessionmaker, session_id)

    await _settle_through_provider(
        sessionmaker, settings, frozen_clock, session_id, tranche_ids, out_at
    )

    if holder == "clock_out_first":
        # Approval after the cancellation already settled the recorded minutes must be a
        # truthful, non-duplicating record (D-16-L).
        ledger_before_approval = await _ledger_snapshot(sessionmaker, tranche_ids)
        ops_before_approval = await _tranche_ops(sessionmaker, session_id)
        await _settle_at_deadline(sessionmaker, session_id, out_at)
        assert await _ledger_snapshot(sessionmaker, tranche_ids) == ledger_before_approval
        assert len(await _tranche_ops(sessionmaker, session_id)) == len(ops_before_approval)

    # Protected base = max(earned 10 000, guarantee 10 000) = 10 000; remainder refunded.
    await _assert_settled(
        sessionmaker,
        session_id,
        job_id,
        tranche_ids,
        out_at,
        released=10_000,
        refunded=30_000,
    )


@pytest.mark.parametrize(
    ("earned_minutes", "released", "refunded"),
    [
        (60, 20_000, 20_000),  # earned 10 000 < guarantee 20 000 -> protected 20 000
        (120, 20_000, 20_000),  # earned 20 000 == guarantee 20 000 -> protected 20 000
        (180, 30_000, 10_000),  # earned 30 000 > guarantee 20 000 -> protected 30 000
    ],
)
async def test_trusted_guarantee_survives_deferred_approval_through_confirmation(
    sessionmaker: Any,
    truncate_tables: None,
    frozen_clock: Any,
    test_settings: Any,
    tmp_path: Any,
    earned_minutes: int,
    released: int,
    refunded: int,
) -> None:
    """Cancellation while CLOCKED_IN with a trusted 50 % guarantee, then deferred approval.

    The hold records the 20 000 guarantee; the later clock-out records the actual minutes;
    auto-approval must resolve max(earned, guarantee) from that preserved evidence.
    """
    settings = settings_for(test_settings, tmp_path)
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)  # clock-in + employer confirm
    cancel_at = START + dt.timedelta(minutes=30)
    async with UnitOfWork(sessionmaker) as uow:
        result = await pay_cancellation.cancel_with_settlement(
            uow.session,
            job_id=job_id,
            actor=employer,
            worker_cancel=False,
            reason="employer cancels while the worker is on shift",
            now=cancel_at,
            settings=_settings(),
        )
    assert len(result["held_for_work_in_progress"]) == 1
    assert await _tranche_ops(sessionmaker, session_id) == []  # held, nothing moved yet

    async with UnitOfWork(sessionmaker) as uow:
        held = (
            await uow.session.execute(
                select(HourlySessionEvent).where(
                    HourlySessionEvent.session_id == session_id,
                    HourlySessionEvent.reason == "employer_cancel_compensation_hold",
                )
            )
        ).scalar_one()
    assert held.evidence["obligation_paise"] == 20_000  # the trusted 50 % guarantee

    out_at = START + dt.timedelta(minutes=earned_minutes)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
        )
    row = await _session(sessionmaker, session_id)
    assert row.status == "CLOCKED_OUT" and row.worked_minutes == earned_minutes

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
