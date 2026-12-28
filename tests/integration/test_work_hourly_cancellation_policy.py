"""Prompt 16 §3: hourly employer-cancellation guarantee regressions.

Four-hour session at 10 000 paise/hour: the immutable original contracted base
value is 40 000 paise. Percentages are the frozen booking terms
(``cancel_late_comp_pct`` 25 %, ``cancel_after_arrival_pct`` 50 %).

Policy (D-16-O): the protected base entitlement is
``max(earned_base_wage, applicable_cancellation_guarantee)``, carved only from
this session's own base principal, never beyond captured-and-available capacity,
and never re-paying anything already released.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.errors import Conflict
from app.core.uow import UnitOfWork
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentRecord,
    PaymentCapture,
    PaymentOperation,
)
from app.db.models.trust_ops import HonourEvent
from app.db.models.work import (
    HourlyAdditionalWorkAuthorization,
    HourlySession,
    HourlySessionEvent,
)
from app.modules.payments import service as pay_service
from app.modules.payments.schemas import ExternalDeclarationCreate
from app.modules.work import hourly_lifecycle
from sqlalchemy import select

from tests.integration.test_work_hourly_execution import (
    BASE_AMOUNT,
    START,
    _cancel_job,
    _rows,
    _seed_hourly,
    _session_row,
    _settings,
    _tranche_ops,
)

pytestmark = pytest.mark.integration

FREE_WINDOW = dt.timedelta(hours=12)


@pytest.fixture(autouse=True)
def _isolate(truncate_tables: None) -> None:
    return None


async def _trusted_arrival(sessionmaker: Any, session_id: uuid.UUID, *, at: dt.datetime) -> None:
    """Worker clock-in plus the employer's auditable confirmation (trusted)."""
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_in(
            uow.session, session_id=session_id, actor_id=employer["worker"], now=at
        )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.confirm_clock_in(
            uow.session,
            session_id=session_id,
            actor_id=employer["employer"],
            actor_type="employer",
            now=at + dt.timedelta(seconds=30),
        )


async def _employer_of(sessionmaker: Any, session_id: uuid.UUID) -> dict[str, uuid.UUID]:
    from app.db.models.jobs import BookingAssignment, Job

    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        assignment = await uow.session.raw.get_one(BookingAssignment, row.assignment_id)
        job = await uow.session.raw.get_one(Job, assignment.job_id)
    return {"employer": job.employer_id, "worker": assignment.worker_id, "job": job.id}


async def _clock_out(sessionmaker: Any, session_id: uuid.UUID, at: dt.datetime) -> None:
    employer = await _employer_of(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.clock_out(
            uow.session,
            session_id=session_id,
            actor_id=employer["worker"],
            now=at,
            settings=_settings(),
        )


async def _ops(sessionmaker: Any, session_id: uuid.UUID) -> list[tuple[str, int]]:
    return sorted(
        (op.kind, int(op.requested_amount_paise))
        for op in await _tranche_ops(sessionmaker, session_id)
    )


async def _honour_rows(sessionmaker: Any, user_id: uuid.UUID, event_type: str) -> list[Any]:
    return await _rows(
        sessionmaker,
        select(HonourEvent).where(
            HonourEvent.user_id == user_id, HonourEvent.event_type == event_type
        ),
    )


async def _conserved(sessionmaker: Any, session_id: uuid.UUID) -> tuple[int, int, int]:
    """(captured, released, refunded) — the ledger must always balance."""
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(HourlySession, session_id)
        captures = list(
            (
                await uow.session.execute(
                    select(PaymentCapture).where(PaymentCapture.assignment_id == row.assignment_id)
                )
            )
            .scalars()
            .all()
        )
    captured = sum(int(c.actual_paise) for c in captures)
    ops = await _ops(sessionmaker, session_id)
    released = sum(amount for kind, amount in ops if kind == "RELEASE")
    refunded = sum(amount for kind, amount in ops if kind == "REFUND")
    return captured, released, refunded


async def test_guarantee_boundaries_around_the_twelve_hour_window(
    sessionmaker: Any,
) -> None:
    """Early cancel pays nothing; exactly 12h pays 25 % with no Honour penalty."""
    # 12h + 1s before the scheduled start: outside the window entirely.
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _cancel_job(sessionmaker, job_id, employer, START - FREE_WINDOW - dt.timedelta(seconds=1))
    assert await _ops(sessionmaker, session_id) == [("REFUND", BASE_AMOUNT)]
    assert await _honour_rows(sessionmaker, employer, "employer_late_cancel") == []
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 0, BASE_AMOUNT)

    # Exactly at the boundary: 25 % guarantee, no late-cancellation penalty.
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _cancel_job(sessionmaker, job_id, employer, START - FREE_WINDOW)
    assert await _ops(sessionmaker, session_id) == [("REFUND", 30_000), ("RELEASE", 10_000)]
    assert await _honour_rows(sessionmaker, employer, "employer_late_cancel") == []
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 10_000, 30_000)

    # One second inside the window: same guarantee, plus the existing penalty.
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _cancel_job(sessionmaker, job_id, employer, START - FREE_WINDOW + dt.timedelta(seconds=1))
    assert await _ops(sessionmaker, session_id) == [("REFUND", 30_000), ("RELEASE", 10_000)]
    assert len(await _honour_rows(sessionmaker, employer, "employer_late_cancel")) == 1


async def test_trusted_arrival_without_performed_work_pays_half_the_base_value(
    sessionmaker: Any,
) -> None:
    """Arrival confirmed and zero payable minutes recorded: 50 % guarantee."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    # One performed minute: attendance resolved at once, work barely begun.
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=1))
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=2))
    ops = await _ops(sessionmaker, session_id)
    assert sum(amount for kind, amount in ops if kind == "RELEASE") == 20_000
    assert sum(amount for kind, amount in ops if kind == "REFUND") == 20_000
    assert len([1 for kind, _ in ops if kind == "RELEASE"]) == 2
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 20_000, 20_000)
    row = await _session_row(sessionmaker, session_id)
    assert row.worked_minutes == 1


async def test_one_earned_hour_is_topped_up_to_the_arrival_guarantee(
    sessionmaker: Any,
) -> None:
    """Earned 10 000 is protected to 20 000: the extra 10 000 is compensation."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=60))
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=61))
    assert await _ops(sessionmaker, session_id) == [
        ("REFUND", 20_000),
        ("RELEASE", 10_000),
        ("RELEASE", 10_000),
    ]
    async with UnitOfWork(sessionmaker) as uow:
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation)
                    .join(EscrowTranche, EscrowTranche.id == PaymentOperation.tranche_id)
                    .where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
    # Two releases prove the earned wage and the top-up are distinct obligations.
    assert len([1 for op in operations if op.kind == "RELEASE"]) == 2
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 20_000, 20_000)


async def test_earned_minutes_at_or_above_the_guarantee_are_never_reduced(
    sessionmaker: Any,
) -> None:
    """3h pays 30 000 (no compensation); 4h pays the full 40 000, refund 0."""
    for minutes, released, refunded in ((180, 30_000, 10_000), (240, 40_000, 0)):
        employer, _worker, job_id, session_id = await _seed_hourly(
            sessionmaker, payment_mode="ESCROW", fund=True
        )
        await _trusted_arrival(sessionmaker, session_id, at=START)
        await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=minutes))
        await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=minutes + 1))
        ops = await _ops(sessionmaker, session_id)
        assert sum(amount for kind, amount in ops if kind == "RELEASE") == released
        assert sum(amount for kind, amount in ops if kind == "REFUND") == refunded
        assert len([1 for kind, _ in ops if kind == "RELEASE"]) == 1
        assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, released, refunded)


async def test_on_the_way_alone_is_not_a_trusted_arrival(sessionmaker: Any) -> None:
    """A transit signal never qualifies for the 50 % arrival guarantee."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.on_the_way(
            uow.session,
            session_id=session_id,
            actor_id=worker,
            now=START - dt.timedelta(minutes=20),
        )
    await _cancel_job(sessionmaker, job_id, employer, START - dt.timedelta(hours=1))
    assert await _ops(sessionmaker, session_id) == [("REFUND", 30_000), ("RELEASE", 10_000)]


async def test_unresolved_clock_out_holds_the_principal_and_records_evidence(
    sessionmaker: Any,
) -> None:
    """Unresolved attendance: no irreversible refund, guarantee recorded for review."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    result = await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=30))
    assert len(result["held_for_work_in_progress"]) == 1
    assert await _ops(sessionmaker, session_id) == []
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 0, 0)
    row = await _session_row(sessionmaker, session_id)
    assert row.status == "CLOCKED_IN" and row.clock_out_at is None
    evidence = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.session_id == session_id,
            HourlySessionEvent.reason == "employer_cancel_compensation_hold",
        ),
    )
    assert len(evidence) == 1
    assert evidence[0].evidence["obligation_paise"] == 20_000


async def test_an_existing_partial_payout_is_never_paid_twice(sessionmaker: Any) -> None:
    """Approval released the wage already: cancellation adds no second release."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=65),
            settings=_settings(),
        )
    before = sorted(str(op.id) for op in await _tranche_ops(sessionmaker, session_id))
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=70))
    after = sorted(str(op.id) for op in await _tranche_ops(sessionmaker, session_id))
    assert after == before
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 10_000, 30_000)


async def test_additional_work_principal_is_not_consumed_by_the_base_guarantee(
    sessionmaker: Any,
) -> None:
    """The 50 % guarantee is carved from the base principal only."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    async with UnitOfWork(sessionmaker) as uow:
        authorized = await hourly_lifecycle.authorize_additional_work(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            authorized_minutes=30,
            reason="Approved extra half hour",
            now=START - dt.timedelta(minutes=30),
        )
    authorization_id = uuid.UUID(str(authorized["authorization_id"]))
    from tests.integration.test_work_hourly_execution import _fund_authorization

    topup_tranche = await _fund_authorization(sessionmaker, session_id, authorization_id, START)
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=270))
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=271))
    async with UnitOfWork(sessionmaker) as uow:
        topup_ops = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(PaymentOperation.tranche_id == topup_tranche)
                )
            )
            .scalars()
            .all()
        )
        authorization = await uow.session.raw.get_one(
            HourlyAdditionalWorkAuthorization, authorization_id
        )
    assert topup_ops == []  # additional principal untouched by the guarantee
    assert authorization is not None and authorization.status == "FUNDED"
    base_ops = await _ops(sessionmaker, session_id)
    assert sum(amount for kind, amount in base_ops if kind == "RELEASE") == 40_000
    assert sum(amount for kind, amount in base_ops if kind == "REFUND") == 0
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT + 5_000, 40_000, 0)


async def test_cancellation_replay_and_ordering_never_duplicate_compensation(
    sessionmaker: Any,
) -> None:
    """A second cancellation conflicts; the settled ledger is unchanged."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _cancel_job(sessionmaker, job_id, employer, START - FREE_WINDOW)
    settled = await _ops(sessionmaker, session_id)
    with pytest.raises(Conflict):
        await _cancel_job(
            sessionmaker, job_id, employer, START - FREE_WINDOW + dt.timedelta(minutes=1)
        )
    assert await _ops(sessionmaker, session_id) == settled
    assert await _conserved(sessionmaker, session_id) == (BASE_AMOUNT, 10_000, 30_000)


async def test_record_only_cancellation_authorizes_the_protected_obligation(
    sessionmaker: Any,
) -> None:
    """RECORD_ONLY: an obligation, never an ESCROW operation or a payment claim."""
    employer, worker, job_id, session_id = await _seed_hourly(sessionmaker)
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=60))
    result = await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=61))
    assert len(result["record_only_obligations"]) == 1
    async with UnitOfWork(sessionmaker) as uow:
        record = await uow.session.scalar(
            select(ExternalPaymentRecord).where(ExternalPaymentRecord.session_id == session_id)
        )
        assert record is not None
        record_id = record.id
        assert record.agreed_due_paise == 20_000  # max(earned 10 000, guarantee 20 000)
        assert record.balance_paise == 20_000 and record.state == "OUTSTANDING"
        assert record.confirmed_total_paise == 0
        tranches = (
            (
                await uow.session.execute(
                    select(EscrowTranche).where(EscrowTranche.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
    assert tranches == []
    row = await _session_row(sessionmaker, session_id)
    assert row.payment_state == "DUE"

    # The declaration path honours the authorized obligation exactly.
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=20_000, method="CASH", masked_reference="**cash"
            ),
            now=START + dt.timedelta(hours=1),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=START + dt.timedelta(hours=2),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
    assert record.state == "SETTLED" and record.balance_paise == 0


async def test_record_only_early_cancellation_obliges_nothing(sessionmaker: Any) -> None:
    """Outside the window, without arrival or work, no obligation is invented."""
    employer, _worker, job_id, session_id = await _seed_hourly(sessionmaker)
    result = await _cancel_job(
        sessionmaker, job_id, employer, START - FREE_WINDOW - dt.timedelta(seconds=1)
    )
    assert result["record_only_obligations"] == []
    assert (
        await _rows(
            sessionmaker,
            select(ExternalPaymentRecord).where(ExternalPaymentRecord.session_id == session_id),
        )
        == []
    )


async def test_worker_cancellation_creates_no_employer_guarantee(sessionmaker: Any) -> None:
    """Worker-initiated cancellation keeps the existing protections only."""
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="ESCROW", fund=True
    )
    await _cancel_job(sessionmaker, job_id, worker, START - dt.timedelta(hours=1), worker=True)
    assert await _ops(sessionmaker, session_id) == [("REFUND", BASE_AMOUNT)]
    assert len(await _honour_rows(sessionmaker, worker, "worker_cancel")) == 1
    assert await _honour_rows(sessionmaker, employer, "employer_late_cancel") == []


async def _approve_record_only_one_hour(
    sessionmaker: Any,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed, arrive, work one hour and approve.

    Approval establishes the immutable RECORD_ONLY obligation
    ``agreed = earned = 10_000`` while the D-16-O arrival guarantee on the
    40_000 base is 20_000 — strictly above the established obligation.
    """
    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=60))
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=61),
            settings=_settings(),
        )
    return employer, worker, job_id, session_id


async def _record_of(sessionmaker: Any, session_id: uuid.UUID) -> ExternalPaymentRecord:
    """The primary RECORD_ONLY obligation for the session."""
    async with UnitOfWork(sessionmaker) as uow:
        record_id = await uow.session.scalar(
            select(ExternalPaymentRecord.id).where(
                ExternalPaymentRecord.session_id == session_id,
                ExternalPaymentRecord.kind == "primary",
            )
        )
        assert record_id is not None
        record = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
    return record


async def _records_of(sessionmaker: Any, session_id: uuid.UUID) -> list[ExternalPaymentRecord]:
    """All RECORD_ONLY records for the session, primary first."""
    async with UnitOfWork(sessionmaker) as uow:
        rows = list(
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
    rows.sort(key=lambda r: (0 if r.kind == "primary" else 1, str(r.created_at), str(r.id)))
    return rows


async def _declare_and_confirm(
    sessionmaker: Any,
    *,
    employer: uuid.UUID,
    worker: uuid.UUID,
    session_id: uuid.UUID,
    amount_paise: int,
    at: dt.datetime,
) -> None:
    """Employer declares a cash payment; the worker confirms receipt."""
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=amount_paise, method="CASH", masked_reference="**cash"
            ),
            now=at,
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=at + dt.timedelta(hours=1),
            settings=_settings(),
        )


async def test_record_only_cancel_after_approval_never_rewrites_identity(
    sessionmaker: Any,
) -> None:
    """§1-A: guarantee above the established obligation becomes a supplement.

    Obligation 10_000 (one approved hour), D-16-O arrival guarantee 20_000
    (50% of the 40_000 base). The primary ``agreed_due_paise`` is a 0005
    immutable identity and never grows; the excess 10_000 is a distinct
    supplemental obligation row. Total protected entitlement 20_000, total
    outstanding 20_000, primary facts untouched.
    """
    employer, _worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    before = await _record_of(sessionmaker, session_id)
    assert before.agreed_due_paise == 10_000
    assert before.balance_paise == 10_000 and before.state == "OUTSTANDING"

    result = await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=62))

    after = await _record_of(sessionmaker, session_id)
    assert after.agreed_due_paise == 10_000  # identity never grows
    assert after.balance_paise == 10_000
    assert after.confirmed_total_paise == 0 and after.waived_paise == 0
    assert after.state == "OUTSTANDING"
    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 2
    supplement = records[1]
    assert supplement.kind == "cancellation_supplement"
    assert supplement.agreed_due_paise == 10_000
    assert supplement.balance_paise == 10_000
    assert supplement.confirmed_total_paise == 0 and supplement.waived_paise == 0
    assert supplement.state == "OUTSTANDING"
    assert sum(int(r.balance_paise) for r in records) == 20_000
    assert result["record_only_obligations"] == [str(after.id), str(supplement.id)]
    assert await _ops(sessionmaker, session_id) == []  # no ESCROW artefact
    events = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.event_key == f"hourly:{session_id}:employer_cancel_compensation"
        ),
    )
    assert len(events) == 1
    assert events[0].evidence["obligation_paise"] == 20_000
    assert events[0].evidence["base_release_paise"] == 20_000


async def test_record_only_cancel_after_approval_preserves_partial_confirmation(
    sessionmaker: Any,
) -> None:
    """§2: a partial external confirmation survives a later cancellation."""
    employer, worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    async with UnitOfWork(sessionmaker) as uow:
        declared = await pay_service.declare_external_payment(
            uow.session,
            actor_id=employer,
            unit_id=session_id,
            unit_type="session",
            body=ExternalDeclarationCreate(
                amount_paise=4_000, method="CASH", masked_reference="**cash"
            ),
            now=START + dt.timedelta(hours=2),
        )
    async with UnitOfWork(sessionmaker) as uow:
        await pay_service.respond_external_payment(
            uow.session,
            actor_id=worker,
            declaration_id=uuid.UUID(str(declared["id"])),
            decision="confirm",
            now=START + dt.timedelta(hours=3),
            settings=_settings(),
        )
    before = await _record_of(sessionmaker, session_id)
    assert before.confirmed_total_paise == 4_000 and before.balance_paise == 6_000

    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(hours=4))

    # §1-B: confirmed 4_000 stays; outstanding = 6_000 primary + 10_000
    # supplement = 16_000 of the 20_000 protected entitlement.
    after = await _record_of(sessionmaker, session_id)
    assert after.agreed_due_paise == 10_000
    assert after.confirmed_total_paise == 4_000  # receipt never lost
    assert after.balance_paise == 6_000
    assert after.waived_paise == 0
    assert after.state == "PARTIALLY_PAID"
    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 2
    assert records[1].kind == "cancellation_supplement"
    assert records[1].balance_paise == 10_000
    assert sum(int(r.confirmed_total_paise) for r in records) == 4_000
    assert sum(int(r.balance_paise) for r in records) == 16_000


async def test_record_only_cancel_after_approval_runs_as_restricted_runtime(
    sessionmaker: Any, test_database_url: str
) -> None:
    """§2/§14: the same cancellation succeeds under real ``mokama_app``."""
    from app.modules.payments.cancellation import cancel_with_settlement
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from tests.integration.test_honour_merge_gate import _runtime_engine

    employer, _worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    owner, runtime, password = await _runtime_engine(test_database_url)
    runtime_sessions = async_sessionmaker(runtime, expire_on_commit=False, autoflush=False)
    try:
        async with UnitOfWork(runtime_sessions) as uow:
            assert await uow.session.scalar(text("SELECT current_user")) == "mokama_app"
            await cancel_with_settlement(
                uow.session,
                job_id=job_id,
                actor=employer,
                worker_cancel=False,
                reason="Employer cancelled the hourly shift",
                now=START + dt.timedelta(hours=2),
                settings=_settings(),
            )
    finally:
        async with owner.begin() as connection:
            command = await connection.scalar(
                text("SELECT format('ALTER ROLE mokama_app PASSWORD %L', CAST(:password AS text))"),
                {"password": None},
            )
            await connection.execute(text(command))
        await runtime.dispose()
        await owner.dispose()
        del password
    # §1-H: the restricted runtime creates the supplement too, with the
    # primary identity and balance untouched and no privilege error.
    after = await _record_of(sessionmaker, session_id)
    assert after.agreed_due_paise == 10_000 and after.balance_paise == 10_000
    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 2
    assert records[1].kind == "cancellation_supplement"
    assert records[1].agreed_due_paise == 10_000 and records[1].balance_paise == 10_000


async def test_record_only_cancel_replay_never_duplicates_obligation_or_event(
    sessionmaker: Any,
) -> None:
    """§2: replaying cancellation after the first commit is a clean refusal.

    The assignment has left the cancellable statuses, so the replay raises
    ``Conflict`` before touching money: exactly one obligation row and one
    compensation evidence event exist, byte-identical to the first outcome.
    """
    employer, _worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=62))
    first = await _record_of(sessionmaker, session_id)
    snapshot = (
        first.agreed_due_paise,
        first.confirmed_total_paise,
        first.balance_paise,
        first.waived_paise,
        first.state,
        first.version,
    )
    with pytest.raises(Conflict):
        await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=63))
    second = await _record_of(sessionmaker, session_id)
    assert (
        second.agreed_due_paise,
        second.confirmed_total_paise,
        second.balance_paise,
        second.waived_paise,
        second.state,
        second.version,
    ) == snapshot
    # §1-E: exactly one supplemental obligation survives the replay.
    records = await _records_of(sessionmaker, session_id)
    assert [r.kind for r in records] == ["primary", "cancellation_supplement"]
    assert records[1].agreed_due_paise == 10_000 and records[1].balance_paise == 10_000
    events = await _rows(
        sessionmaker,
        select(HourlySessionEvent).where(
            HourlySessionEvent.event_key == f"hourly:{session_id}:employer_cancel_compensation"
        ),
    )
    assert len(events) == 1


async def test_worker_cancel_after_approval_leaves_record_identity_untouched(
    sessionmaker: Any,
) -> None:
    """§2: worker-initiated cancellation never creates or grows an obligation."""
    _employer, worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    before = await _record_of(sessionmaker, session_id)
    await _cancel_job(sessionmaker, job_id, worker, START + dt.timedelta(minutes=62), worker=True)
    after = await _record_of(sessionmaker, session_id)
    assert after.agreed_due_paise == before.agreed_due_paise == 10_000
    assert after.balance_paise == before.balance_paise == 10_000
    assert after.confirmed_total_paise == before.confirmed_total_paise == 0
    assert after.waived_paise == before.waived_paise == 0
    assert after.version == before.version
    assert (
        await _rows(
            sessionmaker,
            select(HourlySessionEvent).where(
                HourlySessionEvent.event_key == f"hourly:{session_id}:employer_cancel_compensation"
            ),
        )
        == []
    )


async def test_daily_record_only_cancel_after_dispute_decision_preserves_waiver(
    sessionmaker: Any, frozen_clock: Any
) -> None:
    """§2.5/§2.8: daily RECORD_ONLY cancellation never rewrites decided facts.

    Day 1 carries a dispute-decided obligation (agreed 60_000, waived 30_000
    by a 50/50 split). The employer's later cancellation of the assignment
    must leave the identity, the confirmed history and the waiver untouched.
    """
    from app.modules.payments.cancellation import cancel_with_settlement

    from tests.integration.test_disputes import (
        NOW,
        _admin,
        _decide,
        _decide_body,
        _raise,
        daily_booking,
    )
    from tests.integration.test_disputes_admin import _record_obligation

    ids = await daily_booking(sessionmaker, frozen_clock, mode="RECORD_ONLY", wage=60_000, days=2)
    record_id = await _record_obligation(sessionmaker, ids, agreed=60_000)
    frozen_clock.set(NOW)
    admin = await _admin(sessionmaker)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    await _decide(sessionmaker, frozen_clock, uuid.UUID(view["id"]), admin, _decide_body())
    async with UnitOfWork(sessionmaker) as uow:
        decided = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
    assert decided.waived_paise == 30_000 and decided.balance_paise == 30_000

    # The synthetic assignment sits in the unfunded state so the
    # cancellation runs the supported no-Honour path (Honour's shift-window
    # validation is orthogonal to the record-preservation contract here).
    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, ids["assignment"])
        assignment.status = "accepted_awaiting_funding"
    async with UnitOfWork(sessionmaker) as uow:
        await cancel_with_settlement(
            uow.session,
            job_id=ids["job"],
            actor=ids["employer"],
            worker_cancel=False,
            reason="Employer cancelled the remaining work",
            now=NOW + dt.timedelta(hours=1),
            settings=_settings(),
        )
    async with UnitOfWork(sessionmaker) as uow:
        after = await uow.session.raw.get_one(ExternalPaymentRecord, record_id)
    assert after.agreed_due_paise == 60_000
    assert after.confirmed_total_paise == 0
    assert after.waived_paise == 30_000
    assert after.balance_paise == 30_000
    assert after.state == "OUTSTANDING"


# ---------------------------------------------------------------------------
# Prompt 17 final correction §1: the RECORD_ONLY guarantee supplement.
# Obligation 10_000, guarantee 20_000: the excess 10_000 must survive as a
# distinct, payable, confirmable, adjudicable supplemental obligation.
# ---------------------------------------------------------------------------


async def test_record_only_cancel_after_full_confirmation_supplements_remainder(
    sessionmaker: Any, frozen_clock: Any
) -> None:
    """§1-C: original fully confirmed; the supplement still owes 10_000.

    Full confirmation flips the session to PAID (terminal) — on a
    multi-session assignment the employer may still cancel the remaining
    work, and the guarantee excess over the confirmed obligation survives as
    a supplement that stays declarable, confirmable and adjudicable even
    though the session status itself never leaves PAID.
    """
    from tests.integration.test_disputes import _admin, _decide, _decide_body, _raise

    employer, worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    await _declare_and_confirm(
        sessionmaker,
        employer=employer,
        worker=worker,
        session_id=session_id,
        amount_paise=10_000,
        at=START + dt.timedelta(hours=2),
    )
    primary = await _record_of(sessionmaker, session_id)
    assert primary.state == "SETTLED" and primary.balance_paise == 0
    settled = await _session_row(sessionmaker, session_id)
    assert settled.status == "PAID"
    assert settled.payment_state == "SETTLED"
    assert settled.payment_settled_at is not None

    # The single-session fixture completed with the settlement; return the
    # assignment and job to in_progress as a multi-session assignment would
    # sit while later sessions are pending, so the employer's cancellation
    # of the remaining work is reachable.
    from app.db.models.jobs import Job

    async with UnitOfWork(sessionmaker) as uow:
        assignment = await uow.session.raw.get_one(BookingAssignment, settled.assignment_id)
        assignment.status = "in_progress"
        job = await uow.session.raw.get_one(Job, assignment.job_id)
        job.status = "IN_PROGRESS"

    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(hours=4))

    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 2
    assert records[0].agreed_due_paise == 10_000
    assert records[0].confirmed_total_paise == 10_000  # confirmation preserved
    assert records[0].state == "SETTLED"
    assert records[1].kind == "cancellation_supplement"
    assert records[1].confirmed_total_paise == 0
    assert records[1].balance_paise == 10_000  # supplemental outstanding
    unit = await _session_row(sessionmaker, session_id)
    assert unit.status == "PAID"  # terminal session state untouched
    assert unit.payment_state == "PARTIALLY_PAID"  # 10_000 of 20_000 confirmed
    assert unit.payment_settled_at is None

    # The supplement on a PAID unit remains adjudicable as a FINANCIAL dispute.
    frozen_clock.set(START + dt.timedelta(hours=5))
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    decided = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    assert decided["settlement_status"] == "ADJUDICATED_OUTSTANDING"
    records = await _records_of(sessionmaker, session_id)
    assert records[1].balance_paise == 10_000 and records[1].waived_paise == 0

    await _declare_and_confirm(
        sessionmaker,
        employer=employer,
        worker=worker,
        session_id=session_id,
        amount_paise=10_000,
        at=START + dt.timedelta(hours=8),
    )
    records = await _records_of(sessionmaker, session_id)
    assert records[1].state == "SETTLED" and records[1].confirmed_total_paise == 10_000
    unit = await _session_row(sessionmaker, session_id)
    assert unit.payment_state == "SETTLED"
    assert unit.payment_settled_at is not None


async def test_record_only_guarantee_below_earned_creates_no_supplement(
    sessionmaker: Any,
) -> None:
    """§1-D: earned 30_000 above the 20_000 guarantee — no duplicated pay."""
    employer, _worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=180))
    async with UnitOfWork(sessionmaker) as uow:
        await hourly_lifecycle.approve(
            uow.session,
            session_id=session_id,
            actor_id=employer,
            actor_type="employer",
            now=START + dt.timedelta(minutes=181),
            settings=_settings(),
        )
    primary = await _record_of(sessionmaker, session_id)
    assert primary.agreed_due_paise == 30_000

    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=182))

    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 1  # protected == established obligation, no excess
    assert records[0].agreed_due_paise == 30_000
    assert records[0].balance_paise == 30_000


async def test_record_only_supplement_occurrence_key_is_unique_in_database(
    sessionmaker: Any,
) -> None:
    """§1-E (storage layer): the occurrence key admits exactly one supplement."""
    from sqlalchemy.exc import IntegrityError

    employer, _worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=62))
    records = await _records_of(sessionmaker, session_id)
    supplement = records[1]
    assert supplement.occurrence_key is not None
    row = await _session_row(sessionmaker, session_id)
    with pytest.raises(IntegrityError):
        async with UnitOfWork(sessionmaker) as uow:
            uow.session.raw.add(
                ExternalPaymentRecord(
                    assignment_id=row.assignment_id,
                    payment_mode="RECORD_ONLY",
                    work_day_id=None,
                    session_id=session_id,
                    agreed_due_paise=10_000,
                    confirmed_total_paise=0,
                    balance_paise=10_000,
                    state="OUTSTANDING",
                    version=1,
                    kind="cancellation_supplement",
                    occurrence_key=supplement.occurrence_key,
                )
            )
            await uow.session.flush()
    assert len(await _records_of(sessionmaker, session_id)) == 2


async def test_record_only_supplement_is_payable_and_settles_only_at_zero_total(
    sessionmaker: Any,
) -> None:
    """§1-G: declarations drain primary then supplement; SETTLED needs both."""
    employer, worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=62))

    await _declare_and_confirm(
        sessionmaker,
        employer=employer,
        worker=worker,
        session_id=session_id,
        amount_paise=10_000,
        at=START + dt.timedelta(hours=2),
    )
    records = await _records_of(sessionmaker, session_id)
    assert records[0].state == "SETTLED" and records[0].confirmed_total_paise == 10_000
    assert records[1].state == "OUTSTANDING" and records[1].balance_paise == 10_000
    unit = await _session_row(sessionmaker, session_id)
    assert unit.payment_state == "PARTIALLY_PAID"  # supplement still owed
    assert unit.payment_settled_at is None

    await _declare_and_confirm(
        sessionmaker,
        employer=employer,
        worker=worker,
        session_id=session_id,
        amount_paise=10_000,
        at=START + dt.timedelta(hours=4),
    )
    records = await _records_of(sessionmaker, session_id)
    assert records[1].state == "SETTLED" and records[1].confirmed_total_paise == 10_000
    unit = await _session_row(sessionmaker, session_id)
    assert unit.payment_state == "SETTLED"
    assert unit.payment_settled_at is not None
    assert sum(int(r.confirmed_total_paise) for r in records) == 20_000


async def test_record_only_supplement_is_adjudicable(sessionmaker: Any, frozen_clock: Any) -> None:
    """§1-G: a dispute over the unit adjudicates across primary + supplement."""
    from app.db.models.disputes import DisputeAllocation

    from tests.integration.test_disputes import _admin, _decide, _decide_body, _raise

    employer, worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(minutes=62))
    await _declare_and_confirm(
        sessionmaker,
        employer=employer,
        worker=worker,
        session_id=session_id,
        amount_paise=10_000,
        at=START + dt.timedelta(hours=2),
    )
    frozen_clock.set(START + dt.timedelta(hours=5))
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    decided = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(decision="FAVOUR_WORKER", split_worker_pct=None),
    )
    assert decided["settlement_status"] == "ADJUDICATED_OUTSTANDING"
    async with UnitOfWork(sessionmaker) as uow:
        allocations = list(
            (
                await uow.session.execute(
                    select(DisputeAllocation)
                    .where(DisputeAllocation.dispute_id == uuid.UUID(view["id"]))
                    .order_by(DisputeAllocation.created_at, DisputeAllocation.id)
                )
            )
            .scalars()
            .all()
        )
    records = await _records_of(sessionmaker, session_id)
    assert len(allocations) == 2
    by_record = {a.external_record_id: a for a in allocations}
    # Primary is fully confirmed already: no floor, no new entitlement.
    assert by_record[records[0].id].protected_paise == 0
    assert by_record[records[0].id].worker_new_paise == 0
    # The supplement is the protected guarantee floor: fully the worker's.
    assert by_record[records[1].id].protected_paise == 10_000
    assert by_record[records[1].id].worker_new_paise == 10_000
    assert by_record[records[1].id].employer_refund_paise == 0
    assert records[1].balance_paise == 10_000 and records[1].waived_paise == 0

    await _declare_and_confirm(
        sessionmaker,
        employer=employer,
        worker=worker,
        session_id=session_id,
        amount_paise=10_000,
        at=START + dt.timedelta(hours=8),
    )
    records = await _records_of(sessionmaker, session_id)
    assert records[1].state == "SETTLED"
    unit = await _session_row(sessionmaker, session_id)
    assert unit.payment_state == "SETTLED"


async def test_record_only_cancel_after_partial_waiver_preserves_facts(
    sessionmaker: Any, frozen_clock: Any
) -> None:
    """§1-F: cancellation after adjudication never double-counts the waiver.

    The established obligation (30_000, above the 10_000 earned floor) was
    split 50/50 by a valid decision: waived 10_000, balance 20_000. The later
    employer cancellation computes protected = max(earned 10_000, guarantee
    20_000) = 20_000, which does not exceed the established agreed 30_000, so
    no supplement is created and every decided fact survives byte-identical.
    """
    from tests.integration.test_disputes import _admin, _decide, _decide_body, _raise

    employer, worker, job_id, session_id = await _seed_hourly(
        sessionmaker, payment_mode="RECORD_ONLY"
    )
    await _trusted_arrival(sessionmaker, session_id, at=START)
    await _clock_out(sessionmaker, session_id, START + dt.timedelta(minutes=60))
    row = await _session_row(sessionmaker, session_id)
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            ExternalPaymentRecord(
                assignment_id=row.assignment_id,
                payment_mode="RECORD_ONLY",
                work_day_id=None,
                session_id=session_id,
                agreed_due_paise=30_000,
                confirmed_total_paise=0,
                balance_paise=30_000,
                state="OUTSTANDING",
                version=1,
                kind="primary",
                occurrence_key=None,
            )
        )
    frozen_clock.set(START + dt.timedelta(minutes=90))
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(),
    )
    decided = await _record_of(sessionmaker, session_id)
    assert decided.agreed_due_paise == 30_000
    assert decided.waived_paise == 10_000 and decided.balance_paise == 20_000
    assert decided.confirmed_total_paise == 0

    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(hours=3))

    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 1  # protected 20_000 <= agreed 30_000: no supplement
    after = records[0]
    assert after.agreed_due_paise == 30_000
    assert after.confirmed_total_paise == 0
    assert after.waived_paise == 10_000  # waiver preserved, never resurrected
    assert after.balance_paise == 20_000
    assert (
        int(after.confirmed_total_paise) + int(after.balance_paise) + int(after.waived_paise)
        == 30_000
    )


async def test_record_only_adjudication_before_cancel_cannot_waive_below_guarantee(
    sessionmaker: Any, frozen_clock: Any
) -> None:
    """Final-correction item 2: the prior-waiver precedence probe.

    Owner hypothetical: obligation 10_000, waived 4_000, confirmed 0,
    outstanding 6_000, later protected guarantee 20_000 — would a 10_000
    supplement strand the worker at 16_000? Through supported services that
    state is unreachable: approval creates the primary with
    ``agreed == earned == 10_000`` (hourly_lifecycle), so the D-17-B earned
    floor covers the whole balance and the adjudicable slice above it is
    zero — a pre-cancellation adjudication waives exactly 0 (asserted on
    persisted rows after a genuinely resolved dispute). The cancellation
    supplement then preserves the guarantee in full:
    confirmed 0 + balances (10_000 primary + 10_000 supplement) == 20_000.
    A waiver can only exist where agreed > earned, which services produce
    solely at the terminal cancellation transition itself (agreed ==
    protected), after which no second cancellation can occur.
    """
    from tests.integration.test_disputes import _admin, _decide, _decide_body, _raise

    employer, worker, job_id, session_id = await _approve_record_only_one_hour(sessionmaker)
    before = await _record_of(sessionmaker, session_id)
    assert before.agreed_due_paise == 10_000  # == earned; service-established identity
    assert before.confirmed_total_paise == 0 and before.waived_paise == 0
    assert before.balance_paise == 10_000

    frozen_clock.set(START + dt.timedelta(minutes=90))
    admin = await _admin(sessionmaker)
    view = await _raise(
        sessionmaker,
        frozen_clock,
        actor=worker,
        unit_type="session",
        unit_id=session_id,
        category="other",
    )
    decided_view = await _decide(
        sessionmaker,
        frozen_clock,
        uuid.UUID(view["id"]),
        admin,
        _decide_body(),
    )
    assert decided_view["status"] == "RESOLVED"  # adjudication genuinely ran

    decided = await _record_of(sessionmaker, session_id)
    assert decided.agreed_due_paise == 10_000
    assert decided.waived_paise == 0  # earned floor: zero adjudicable slice
    assert decided.confirmed_total_paise == 0 and decided.balance_paise == 10_000

    await _cancel_job(sessionmaker, job_id, employer, START + dt.timedelta(hours=3))

    records = await _records_of(sessionmaker, session_id)
    assert len(records) == 2
    primary, supplement = records
    # Historical facts (here: the zero waiver) survive byte-identical; the
    # waiver is neither reversed nor deducted a second time.
    assert primary.agreed_due_paise == 10_000
    assert primary.confirmed_total_paise == 0 and primary.waived_paise == 0
    assert primary.balance_paise == 10_000
    assert supplement.kind == "cancellation_supplement"
    assert supplement.agreed_due_paise == 10_000 and supplement.balance_paise == 10_000
    collectible = sum(int(r.confirmed_total_paise) + int(r.balance_paise) for r in records)
    assert collectible == 20_000  # == protected guarantee; nothing stranded
