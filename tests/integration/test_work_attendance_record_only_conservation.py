"""RECORD_ONLY supplement conservation with attendance findings (D-16-O, real services).

Original agreement 10 000 (unconfirmed-arrival guarantee). A qualifying finding raises the
protection to 20 000. Subsequent approved earnings reach 30 000. The gross authorized
obligation must reconcile to exactly 30 000 with only the incremental differences added.
No ESCROW operation, no duplicated supplement and no double-counted confirmed money.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.payments import ExternalPaymentRecord
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_work_attendance_escrow_evidence import (
    _finding,
    _honour_rows,
)
from tests.integration.test_work_hourly_attendance_finding import (
    ARRIVAL,
    CANCEL_AT,
    _cancel_while_on_shift,
    _worker_clock_in_only,
)
from tests.integration.test_work_hourly_execution import _seed_hourly, _settings, _tranche_ops
from tests.integration.test_work_hourly_record_only_guarantee import (
    _confirm,
    _declare_collectible,
)

pytestmark = pytest.mark.integration


async def _records(sessionmaker: Any, session_id: uuid.UUID) -> list[dict[str, Any]]:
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
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "key": row.occurrence_key,
            "agreed": int(row.agreed_due_paise),
            "confirmed": int(row.confirmed_total_paise),
            "balance": int(row.balance_paise),
            "waived": int(row.waived_paise),
        }
        for row in rows
    ]


def _gross(records: list[dict[str, Any]]) -> int:
    return sum(r["agreed"] for r in records)


def _identity_holds(records: list[dict[str, Any]]) -> bool:
    return all(r["agreed"] == r["confirmed"] + r["balance"] + r["waived"] for r in records)


async def test_raised_protection_and_later_earnings_reconcile_without_duplication(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)

    # Step 1: the original agreement is the unconfirmed-arrival guarantee of 10 000.
    records = await _records(sessionmaker, session_id)
    assert _gross(records) == 10_000

    # Step 2: a qualifying finding raises the protection to 20 000 (one supplement of 10 000).
    result = await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=5))
    assert result["money_effect"] == "record_only_topup"
    records = await _records(sessionmaker, session_id)
    assert _gross(records) == 20_000
    assert _identity_holds(records)

    # Step 3: later approved earnings reach 30 000. Clock-out measured from the clock-in.
    out_at = ARRIVAL + dt.timedelta(minutes=180)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session, session_id=session_id, actor_id=worker, now=out_at, settings=_settings()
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
    records = await _records(sessionmaker, session_id)
    assert _gross(records) == 30_000, [(r["kind"], r["agreed"]) for r in records]
    assert _identity_holds(records)
    keys = [r["key"] for r in records]
    assert len(keys) == len(set(keys)), "a supplement was duplicated"
    assert await _tranche_ops(sessionmaker, session_id) == []  # no ESCROW movement

    # Step 4: repeated approval is a replay: it changes no record identity, key or amount.
    snapshot = sorted((r["id"], r["key"], r["agreed"]) for r in records)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=out_at + dt.timedelta(minutes=6),
            settings=_settings(),
        )
    replayed = await _records(sessionmaker, session_id)
    assert sorted((r["id"], r["key"], r["agreed"]) for r in replayed) == snapshot
    with pytest.raises(Conflict):
        await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=7))
    assert _gross(await _records(sessionmaker, session_id)) == 30_000

    # Step 5: partial confirmation. Confirmed money is never double-counted in the gross.
    declared = await _declare_collectible(
        sessionmaker,
        actor_id=employer,
        session_id=session_id,
        amount=4_000,
        now=out_at + dt.timedelta(hours=1),
    )
    await _confirm(
        sessionmaker,
        actor_id=worker,
        declaration_id=declared,
        now=out_at + dt.timedelta(hours=1, minutes=5),
    )
    records = await _records(sessionmaker, session_id)
    assert _gross(records) == 30_000
    assert _identity_holds(records)
    assert sum(r["confirmed"] for r in records) == 4_000
    assert sum(r["balance"] for r in records) == 26_000
    assert await _tranche_ops(sessionmaker, session_id) == []


async def test_finding_does_not_touch_honour_or_create_adverse_records(
    sessionmaker: Any, truncate_tables: None
) -> None:
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    honour_before = await _honour_rows(sessionmaker)
    before = await _records(sessionmaker, session_id)
    result = await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=5))
    assert result["money_effect"] == "record_only_topup"
    after = await _records(sessionmaker, session_id)
    assert _gross(after) > _gross(before)  # the protection rose
    assert {r["kind"] for r in after} <= {"primary", "cancellation_supplement"}
    assert await _honour_rows(sessionmaker) == honour_before
