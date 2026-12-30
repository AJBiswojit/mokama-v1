"""RECORD_ONLY waivers and attendance findings (Prompt 19 Part A, waiver closure).

Two evidence classes, kept separate:

* SERVICE-GENERATED (``test_service_*``): every obligation, dispute decision, cancellation and
  finding is created by the supported services. Reachability is established by execution.
* DATABASE-FIXTURE (``test_fixture_*``): an existing lawful waiver is inserted directly, as the
  Prompt 17 evidence does, to test identity preservation. These are supplemental identity
  evidence only and do not prove that the state is reachable through services.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import ExternalPaymentRecord
from app.db.models.work import HourlySession
from sqlalchemy import select

from tests.integration.test_work_attendance_escrow_evidence import _finding
from tests.integration.test_work_hourly_attendance_finding import (
    CANCEL_AT,
    _cancel_while_on_shift,
    _worker_clock_in_only,
)
from tests.integration.test_work_hourly_execution import _seed_hourly

pytestmark = pytest.mark.integration


async def _records(sessionmaker: Any, session_id: uuid.UUID) -> list[ExternalPaymentRecord]:
    async with UnitOfWork(sessionmaker) as uow:
        rows = (
            (
                await uow.session.raw.execute(
                    select(ExternalPaymentRecord)
                    .where(ExternalPaymentRecord.session_id == session_id)
                    .order_by(ExternalPaymentRecord.kind, ExternalPaymentRecord.occurrence_key)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


def _assert_conserved(rows: list[ExternalPaymentRecord]) -> None:
    for r in rows:
        assert int(r.agreed_due_paise) == (
            int(r.confirmed_total_paise) + int(r.balance_paise) + int(r.waived_paise)
        ), (r.kind, r.agreed_due_paise, r.confirmed_total_paise, r.balance_paise, r.waived_paise)


async def test_service_waiver_is_structurally_zero_and_finding_adds_only_supplement(
    sessionmaker: Any, frozen_clock: Any, truncate_tables: None
) -> None:
    """SERVICE-GENERATED. Dispute waivers on a service-created obligation are zero because the
    unconfirmed-arrival guarantee protects the whole obligation (D-17-B earned floor). A later
    attendance finding adds the incremental supplement only, and a second dispute on the
    supplement is again zero. Gross obligation reconciles to the protected 20 000."""
    from tests.integration.test_disputes import _admin as dispute_admin
    from tests.integration.test_disputes import _decide, _decide_body, _raise

    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    assert [
        (r.kind, int(r.agreed_due_paise)) for r in await _records(sessionmaker, session_id)
    ] == [("primary", 10_000)]

    frozen_clock.set(CANCEL_AT + dt.timedelta(minutes=20))
    moderator = await dispute_admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), moderator, _decide_body())
    primary = (await _records(sessionmaker, session_id))[0]
    assert primary.waived_paise == 0 and primary.balance_paise == 10_000  # zero adjudicable

    await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=30))
    rows = await _records(sessionmaker, session_id)
    assert sorted((r.kind, int(r.agreed_due_paise)) for r in rows) == [
        ("cancellation_supplement", 10_000),
        ("primary", 10_000),
    ]
    assert sum(int(r.agreed_due_paise) for r in rows) == 20_000  # gross = protected
    _assert_conserved(rows)

    frozen_clock.set(CANCEL_AT + dt.timedelta(minutes=40))
    view2 = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    await _decide(sessionmaker, frozen_clock, uuid.UUID(view2["id"]), moderator, _decide_body())
    rows = await _records(sessionmaker, session_id)
    supplement = next(r for r in rows if r.kind == "cancellation_supplement")
    assert supplement.waived_paise == 0 and int(supplement.agreed_due_paise) == 10_000
    assert sum(int(r.agreed_due_paise) for r in rows) == 20_000
    _assert_conserved(rows)


async def test_fixture_existing_waiver_is_preserved_once_through_a_qualifying_finding(
    sessionmaker: Any, truncate_tables: None
) -> None:
    """DATABASE-FIXTURE (supplemental identity evidence). A lawful waiver of 10 000 already
    exists on a primary of 30 000. The protected entitlement after a qualifying finding is
    20 000, which does not exceed the agreed 30 000, so the finding must change nothing: the
    waiver is not reversed, not deducted again, not counted as confirmed and not duplicated."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _worker_clock_in_only(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, row.assignment_id)
        uow.session.raw.add(
            ExternalPaymentRecord(
                assignment_id=assignment.id,
                payment_mode="RECORD_ONLY",
                work_day_id=None,
                session_id=session_id,
                agreed_due_paise=30_000,
                confirmed_total_paise=0,
                balance_paise=20_000,
                waived_paise=10_000,
                state="OUTSTANDING",
                version=1,
                kind="primary",
                occurrence_key=None,
            )
        )
    await _cancel_while_on_shift(sessionmaker, job_id, employer)
    before = await _records(sessionmaker, session_id)
    assert [(r.kind, int(r.agreed_due_paise), r.waived_paise) for r in before] == [
        ("primary", 30_000, 10_000)
    ]

    result = await _finding(sessionmaker, session_id, CANCEL_AT + dt.timedelta(minutes=5))
    assert result["money_effect"] == "record_only_topup"
    after = await _records(sessionmaker, session_id)
    assert len(after) == 1, "no duplicate supplement"
    primary = after[0]
    assert int(primary.agreed_due_paise) == 30_000
    assert primary.waived_paise == 10_000  # preserved exactly, never reversed
    assert primary.confirmed_total_paise == 0  # not counted as confirmed payment
    assert primary.balance_paise == 20_000  # not deducted a second time
    _assert_conserved(after)
