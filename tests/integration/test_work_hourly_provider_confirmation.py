"""Both commit orders of a 40 000-paise hourly cancellation, through final provider confirmation.

The forced orderings (``_run_ordering``) prove the lock contention. This module continues
each ordering through the real outbox publisher, the real synthetic payment dispatcher and
signed provider webhooks, then replays the confirmations. It asserts operation identities,
ledger balance, replay safety, the released/refunded split and the terminal state.

The fixture's earned wage (60 minutes) equals its guarantee (10 000 paise), so this file
does not decide the earned-below/above-guarantee cases; those are covered by
``test_work_hourly_cancellation_policy.py`` (D-16-O).
"""

from __future__ import annotations

import datetime as dt
import uuid
from base64 import urlsafe_b64encode
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.payments import FundingOrder, LedgerEntry, LedgerGroup
from sqlalchemy import select

from tests.integration.test_escrow_lifecycle import event, publish
from tests.integration.test_escrow_lifecycle import settings_for as escrow_settings_for
from tests.integration.test_work_hourly_concurrency import (
    _run_ordering,
    _session,
    _settle_at_deadline,
)
from tests.integration.test_work_hourly_execution import _tranche_ops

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
    _employer, _worker, _job_id, session_id = await _run_ordering(sessionmaker, holder)
    row = await _session(sessionmaker, session_id)
    assert row.clock_out_at is not None and row.worked_minutes == 60
    out_at = row.clock_out_at
    if holder == "cancel_first":
        # Attendance was resolved after the hold; approval (auto-approve) creates the ops.
        await _settle_at_deadline(sessionmaker, session_id, out_at)
    ops_before = await _tranche_ops(sessionmaker, session_id)
    assert ops_before, "a settlement operation must exist before provider submission"
    assert {op.kind for op in ops_before} == {"RELEASE", "REFUND"}
    tranche_ids = {op.tranche_id for op in ops_before if op.tranche_id is not None}
    # The hourly fixture credits the captured principal directly, bypassing checkout.
    # Real checkout records the provider order reference (dispatcher.py ~399), which the
    # refund scope requires; record the same field here for the captured funding order.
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

    # Submission: the real outbox publisher drives the synthetic provider.
    frozen_clock.set(out_at + dt.timedelta(hours=25))
    await publish(sessionmaker, settings, frozen_clock)
    submitted = await _tranche_ops(sessionmaker, session_id)
    assert all(op.status == "SUBMITTED" and op.provider_reference for op in submitted)

    # Final confirmation for each operation, using its own identity and amount.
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

    if holder == "clock_out_first":
        # Approval after the cancellation already settled the recorded minutes must be a
        # truthful, non-duplicating record (D-16-L). Cancel-first ran approval before submission.
        ledger_before_approval = await _ledger_snapshot(sessionmaker, tranche_ids)
        ops_before_approval = await _tranche_ops(sessionmaker, session_id)
        await _settle_at_deadline(sessionmaker, session_id, out_at)
        assert await _ledger_snapshot(sessionmaker, tranche_ids) == ledger_before_approval
        assert len(await _tranche_ops(sessionmaker, session_id)) == len(ops_before_approval)

    final_ops = await _tranche_ops(sessionmaker, session_id)
    released = sum(op.requested_amount_paise for op in final_ops if op.kind == "RELEASE")
    refunded = sum(op.requested_amount_paise for op in final_ops if op.kind == "REFUND")
    # Protected base = max(earned 10 000, guarantee 10 000) = 10 000; remainder refunded.
    assert (released, refunded) == (10_000, 30_000)
    assert released + refunded == 40_000  # the whole principal is conserved
    assert len({op.operation_key for op in final_ops}) == len(final_ops)
    assert len({op.id for op in final_ops}) == len(final_ops)
    for op in final_ops:
        assert op.status == "CONFIRMED", (op.kind, op.status)
        assert op.confirmed_amount_paise == op.requested_amount_paise

    # Ledger: every group balances (debits equal credits) in total.
    entries = await _ledger_snapshot(sessionmaker, tranche_ids)
    debits = sum(amount for direction, amount in entries if direction == "debit")
    total_credit = sum(amount for direction, amount in entries if direction == "credit")
    assert debits == total_credit and debits > 0

    # Honour: an unpaid cancellation settlement writes no completed-work or penalty event.
    from app.db.models.trust_ops import HonourEvent

    async with UnitOfWork(sessionmaker) as uow:
        honour = (
            (await uow.session.execute(select(HonourEvent).where(HonourEvent.job_id == _job_id)))
            .scalars()
            .all()
        )
    assert [(e.event_type, e.delta) for e in honour] == []

    final = await _session(sessionmaker, session_id)
    assert final.clock_out_at == out_at and final.worked_minutes == 60
    assert final.status in {"AUTO_APPROVED", "PAID"}, final.status
    assert final.payment_state == "SETTLED"
    assert final.clock_in_at is not None  # attendance evidence is never erased
